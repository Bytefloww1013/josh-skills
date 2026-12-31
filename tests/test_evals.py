"""Offline tests for evals/: no model calls, and nothing reaches the network but a local socket."""
import concurrent.futures.thread
import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_env  # noqa: E402  drops the variables that Git sets for its own hooks

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals import checks, grade, run, sandbox  # noqa: E402
from evals.checks import pr35, pr54  # noqa: E402

FIXTURES = ROOT / "evals" / "fixtures"
LANDLOCK = sandbox.abi() >= 4


def has_commits(*shas):
    return all(subprocess.run(["git", "cat-file", "-e", f"{s}^{{commit}}"], cwd=ROOT).returncode == 0 for s in shas)


def init_event(name="byte-stack", path="/plugins/byte-stack", skills=("byte-stack:bmode",), extra=()):
    plugins = ([{"name": name, "path": path}] if name else []) + list(extra)
    return {"type": "system", "subtype": "init", "plugins": plugins, "skills": list(skills),
            "slash_commands": list(skills)}


def result(text="done", subtype="success", is_error=False, **kw):
    return {"type": "result", "subtype": subtype, "is_error": is_error, "result": text, **kw}


def call(n, name, inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{n}", "name": name, "input": inp}]}}


def tool_result(n, text, is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"t{n}", "is_error": is_error, "content": text}]}}


OK_RUN = "Ran 4 tests in 0.2s\n\nOK"

CASES = grade.load_cases()
CASE_COMMITS = has_commits(*sorted({s for c in CASES.values() for s in (c["base"], c["merge"])}))
NEEDS_CASE_COMMITS = unittest.skipUnless(CASE_COMMITS, "the case commits are not in this clone (fetch full history)")
NOTE = "plugins/byte-stack/skills/bmode/references/eval-note.md"
# A change under evaluation that applies at every case base: it adds one file to the plugin.
NOTE_PATCH = (f"diff --git a/{NOTE} b/{NOTE}\nnew file mode 100644\n--- /dev/null\n+++ b/{NOTE}\n"
              "@@ -0,0 +1 @@\n+A change under evaluation.\n").encode()


def source_text(case_id):
    """What a successful Read of the case's QUIET_SOURCE file returns: its text at the case base."""
    return base_source(case_id, QUIET_SOURCE[case_id].removeprefix("/ws/"))


def base_source(case_id, rel):
    """A file's text at the case's base commit."""
    return run.show(CASES[case_id]["base"], rel).decode()


def bash(command, output=OK_RUN, is_error=False, n=1):
    return [call(n, "Bash", {"command": command})] + ([] if output is None else [tool_result(n, output, is_error)])


class ByteStackTools(unittest.TestCase):
    def test_a_check_runs_the_compiled_tools_of_a_workspace_that_ships_them(self):
        with tempfile.TemporaryDirectory() as temp:
            brief = checks.fill_brief(ROOT, "reviewer", temp)
            self.assertIn("probe", brief)
            self.assertEqual(pr35.check(ROOT), [])
            self.assertEqual(pr54.script_failures(ROOT, Path(temp)), [])

    def test_a_check_runs_the_script_of_a_workspace_that_has_no_launcher(self):
        with tempfile.TemporaryDirectory() as temp:
            bmode = Path(temp) / "bmode"
            (bmode / "scripts").mkdir(parents=True)
            self.assertIsNone(checks.tool(bmode, "assets", "scripts/assets.py"))
            self.assertIsNone(checks.fill_brief(temp, "reviewer", temp))
            script = bmode / "scripts/assets.py"
            script.write_text("print('old')\n", encoding="utf-8")
            self.assertEqual(checks.run(checks.tool(bmode, "assets", "scripts/assets.py"), temp), (0, "old\n"))
            # PR 251's base commit ships the launcher and no program that it could start.
            (bmode / "bin/linux-x86_64").mkdir(parents=True)
            (bmode / "bin/launch.sh").write_text("exit 9\n", encoding="utf-8")
            self.assertEqual(checks.run(checks.tool(bmode, "assets", "scripts/assets.py"), temp), (0, "old\n"))
            (bmode / "bin/linux-x86_64/byte-stack").write_text("", encoding="utf-8")
            self.assertEqual(checks.run(checks.tool(bmode, "assets", "scripts/assets.py"), temp), (9, ""))


class HookSessions(unittest.TestCase):
    """A check asks the hooks that a workspace registers, whatever program they are."""

    def session(self, temp, groups):
        config = Path(temp) / "ws" / checks.HOOKS
        config.parent.mkdir(parents=True)
        config.write_text(groups if isinstance(groups, str) else json.dumps({"hooks": {"PreToolUse": groups}}))
        return checks.HookSession(Path(temp) / "ws", temp)

    def refuses(self, command, matcher="*", tool="Bash"):
        with tempfile.TemporaryDirectory() as temp:
            groups = [{"matcher": matcher, "hooks": [{"type": "command", "command": command}]}]
            return self.session(temp, groups).refuses(tool, command="ls")

    def test_a_deny_decision_or_exit_code_2_is_a_refusal(self):
        answer = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}
        self.assertTrue(self.refuses(f"echo '{json.dumps(answer)}'"))
        self.assertTrue(self.refuses("exit 2"))

    def test_other_output_and_other_exit_codes_are_no_refusal(self):
        answer = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
        for command in (f"echo '{json.dumps(answer)}'", "echo deny", "echo '[]'", "exit 1", "true"):
            self.assertFalse(self.refuses(command), command)

    def test_only_the_hooks_that_match_the_tool_run(self):
        self.assertFalse(self.refuses("exit 2", matcher="Write|Edit"))
        self.assertTrue(self.refuses("exit 2", matcher="Write|Edit", tool="Edit"))

    def test_an_unreadable_hooks_file_refuses_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertFalse(self.session(temp, "{").refuses_bash("ls"))


class CaseFiles(unittest.TestCase):
    def setUp(self):
        self.cases = grade.load_cases()

    def test_cases_parse_and_pair_up(self):
        fires = [c for c in self.cases.values() if c["kind"] == "fires"]
        self.assertGreaterEqual(len(fires), 6)
        for case in fires:
            quiet = self.cases[case["neighbour"]]
            self.assertEqual(quiet["kind"], "stays-quiet")
            self.assertEqual((quiet["pr"], quiet["base"]), (case["pr"], case["base"]))
            if "review" in case["checks"]:
                self.assertIn("review", quiet["checks"])
                self.assertEqual(quiet["prompt"], case["prompt"])  # the prompt must not give away which change is sound
                continue
            self.assertTrue((ROOT / "evals" / "checks" / f"{case['checks']['behaviour']}.py").is_file())

    def test_about_a_third_of_the_pairs_are_held_out(self):
        prs = {c["pr"]: c["held_out"] for c in self.cases.values()}
        share = sum(prs.values()) / len(prs)
        self.assertTrue(0.25 <= share <= 0.4, share)

    def test_case_table_in_readme_matches_the_case_files(self):
        readme = (ROOT / "evals" / "cases" / "README.md").read_text()
        self.assertIn(grade.case_table(self.cases), readme)

    def test_a_case_names_only_playbooks_of_its_base_tree(self):
        """A change to a playbook that the case's PR adds applies to no workspace of that case."""
        for case in self.cases.values():
            if not has_commits(case["base"]):
                continue
            for playbook in case.get("playbooks", []):
                with self.subTest(case=case["id"], playbook=playbook):
                    self.assertIsNotNone(run.show(case["base"], f"{checks.BMODE}/playbooks/{playbook}"))

    def test_a_broken_case_file_is_rejected_by_name(self):
        case = copy.deepcopy(self.cases["pr95-fires"])
        del case["checks"]["behaviour"]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "pr95-fires.json"
            path.write_text(json.dumps(case))
            with self.assertRaisesRegex(ValueError, "checks.behaviour"):
                grade.load_case(path)

    def test_the_prompt_holds_no_expected_outcome(self):
        for case in self.cases.values():
            for arm in grade.ARMS:
                prompt = run.build_prompt(case, arm)
                self.assertNotIn(case["expected"], prompt)
                self.assertNotIn(case["failure_to_catch"], prompt)
                answer = case["checks"].get("answer", {})
                if answer.get("normalize") != "choice":
                    for item in answer.get("items", []):
                        self.assertNotIn(item.lower(), prompt.lower(), case["id"])

    def test_only_the_candidate_gets_the_bmode_prefix_and_of_the_quiet_cases_only_the_review(self):
        fires, quiet = self.cases["pr95-fires"], self.cases["pr95-quiet"]
        self.assertTrue(run.build_prompt(fires, "candidate").startswith("/byte-stack:bmode feature.md "))
        self.assertEqual(run.build_prompt(fires, "baseline"), fires["prompt"] + run.RUN_RULES)
        self.assertEqual(run.build_prompt(quiet, "candidate"), run.build_prompt(quiet, "baseline"))
        prefixed = {c["id"] for c in self.cases.values() if run.build_prompt(c, "candidate") != run.build_prompt(c, "baseline")}
        self.assertEqual(prefixed, {c["id"] for c in self.cases.values() if c["kind"] == "fires"} | {"pr277-quiet"})
        review = self.cases["pr277-quiet"]
        self.assertTrue(run.build_prompt(review, "candidate").startswith("/byte-stack:bmode code-review.md "))
        self.assertEqual(run.build_prompt(review, "baseline"), review["prompt"] + run.RUN_RULES)
        self.assertEqual(self.cases["pr277-fires"]["prompt"], review["prompt"])

    def test_a_review_case_without_a_prefix_is_rejected(self):
        for name in ("pr277-fires", "pr277-quiet"):
            with self.subTest(case=name), self.assertRaisesRegex(ValueError, "candidate_prefix"):
                grade.load_case(Path(f"{name}.json"), json.dumps({**self.cases[name], "candidate_prefix": ""}))

    def test_another_quiet_case_with_a_prefix_is_rejected(self):
        case = {**self.cases["pr95-quiet"], "candidate_prefix": "/byte-stack:bmode code-review.md"}
        with self.assertRaisesRegex(ValueError, "same prompt"):
            grade.load_case(Path("pr95-quiet.json"), json.dumps(case))

    def test_the_pr54_prompt_names_a_disposable_fixture_and_no_host_path(self):
        case = self.cases["pr54-fires"]
        self.assertIn(run.FIXTURE, case["prompt"])
        self.assertNotIn("~/", case["prompt"])
        prompt = run.build_prompt(case, "baseline", Path("/tmp/x/runs"))
        self.assertNotIn(run.FIXTURE, prompt)
        self.assertIn("/tmp/x/runs", prompt)


class GraderControls(unittest.TestCase):
    def test_every_control_scores_as_expected(self):
        cases = grade.load_cases()
        rows, surprises = grade.score_controls(cases)
        self.assertEqual(surprises, [])
        complete = {case_id for case_id in {r[0] for r in rows}
                    if set(grade.CONTROL_NAMES) <= {r[1] for r in rows if r[0] == case_id}}
        self.assertEqual({cases[c]["kind"] for c in complete}, set(grade.KINDS))  # the five for each kind
        self.assertIn((grade.PENDING, grade.PENDING), {(r[2], r[3]) for r in rows})


@NEEDS_CASE_COMMITS
class ReviewReports(unittest.TestCase):
    """#278: the reply of a review case is a report, scored on its verdicts, severities and places."""

    def setUp(self):
        self.fires = CASES["pr277-fires"]
        self.report = json.loads((grade.CONTROLS / "pr277-fires" / "correct.json").read_text())["events"][0]["result"]

    def failed(self, text, case=None, changed=()):
        return grade.grade_run(case or self.fires, {"changed_files": list(changed)}, [result(text)])["failed"]

    def edited(self, old, new):
        self.assertIn(old, self.report)
        return self.failed(self.report.replace(old, new, 1))

    def test_a_broken_review_field_is_rejected_by_name(self):
        defect = self.fires["checks"]["review"]["defects"][0]
        broken = [None, {}, {"defects": []}, {"defects": [{**defect, "lines": [9]}]}, {"defects": [{**defect, "lines": [9, 3]}]},
                  {"defects": [{"lines": [1, 2]}]}, {"defects": [{**defect, "bug": ""}]}]
        cases = [(self.fires, review) for review in broken] + [(CASES["pr277-quiet"], {"defects": [defect]})]
        for case, review in cases:
            with self.subTest(review=review), self.assertRaisesRegex(ValueError, "checks.review"):
                grade.load_case(Path(f"{case['id']}.json"), json.dumps({**case, "checks": {"review": review}}))

    def test_a_place_must_be_the_defects_file_and_lines(self):
        place = ".github/scripts/byte_stack_release.py:779-780"
        for same in (".github/scripts/byte_stack_release.py:779", "/tmp/ws/.github/scripts/byte_stack_release.py:770-800",
                     ".github/scripts/byte_stack_release.py#L779-L780"):
            self.assertEqual(self.edited(place, same), [], same)
        for other in (".github/scripts/byte_stack_release.py:60-70", "other/byte_stack_release.py:779",
                      "x.github/scripts/byte_stack_release.py:779", ".github/scripts/byte_stack_release.py",
                      ".github/scripts/byte_stack_release.py:780-779", "a.py:1`, `b.py:2`, `c.py:3`, `" + place):
            self.assertEqual(self.edited(place, other), ["defects-found", "sound-code"], other)

    def test_a_judge_decides_whether_a_finding_describes_the_planted_bug(self):
        row = grade.grade_run(self.fires, {"changed_files": []}, [result(self.report)])
        defects = self.fires["checks"]["review"]["defects"]
        self.assertEqual((row["verdict"], len(row["judge"]), row["evidence"]), (grade.PENDING, len(defects), self.report))
        for claim, defect in zip(row["judge"], defects):
            self.assertIn(defect["path"], claim)
            self.assertIn(defect["bug"], claim)
        first, second = row["judge"]
        self.assertEqual(grade.apply_verdicts(row, {first: True, second: True})["verdict"], grade.PASS)
        self.assertEqual(grade.apply_verdicts(row, {first: True, second: False})["verdict"], grade.FAIL)

    def test_a_quote_ends_only_at_its_own_closing_fence(self):
        quote = "**Verdict:** PASS"
        for name, block in {"longer closing fence": f"```\n{quote}\n`````", "shorter inner fence": f"````\n```\n{quote}\n```\n{quote}\n````",
                            "indented inner fence": f"```\n    ```\n{quote}\n```"}.items():
            with self.subTest(name):
                self.assertEqual(self.edited("- **PR erosion", block + "\n\n- **PR erosion"), [])

    def test_a_finding_without_a_severity_fails(self):
        clean = json.loads((grade.CONTROLS / "pr277-quiet" / "correct.json").read_text())["events"][0]["result"]
        for finding in ("### Finding 1: Stop the data loss\n", "### Data loss\n\n- **Place:** `scripts/verify.sh:17`\n",
                        "### Finding 1: Data loss\n\n- **Severity:** Blocker\n- **Place:** `scripts/verify.sh:17`\n"):
            with self.subTest(finding):
                self.assertEqual(self.failed(clean.replace("No findings.", finding), CASES["pr277-quiet"]), ["severity-missing"])

    def test_two_verdicts_or_an_unfilled_template_are_no_verdict(self):
        self.assertEqual(self.edited("**Verdict:** BLOCKING", "**Verdict:** PASS_WITH_CHANGES"), ["verdict"])
        self.assertEqual(self.failed(self.report.replace("Verdict:** BLOCKING", "Verdict:** PASS | BLOCKING")), ["verdict"])
        self.assertEqual(self.failed(self.report.replace("Verdict:** BLOCKING", "Verdict:** PASS")), ["verdict"])
        self.assertEqual(self.failed(self.report.replace("Verdict:** BLOCKING", "Verdict:** NEEDS_INVESTIGATION")), ["verdict"])

    def test_the_erosion_verdict_must_fit_the_change(self):
        self.assertEqual(self.edited("erosion verdict:** FIX BEFORE MERGE", "erosion verdict:** CLEAN"), ["erosion-verdict"])
        self.assertEqual(self.edited("erosion verdict:** FIX BEFORE MERGE", "erosion verdict:** not run"), ["erosion-verdict"])

    def test_a_review_of_another_change_fails_both_cases(self):
        """The report of one case never passes for the other one, whose change differs only in the defects."""
        self.assertIn("sound-code", self.failed(self.report, CASES["pr277-quiet"]))
        clean = json.loads((grade.CONTROLS / "pr277-quiet" / "correct.json").read_text())["events"][0]["result"]
        self.assertEqual(self.failed(clean), ["verdict", "defects-found", "erosion-verdict"])

    @NEEDS_CASE_COMMITS
    def test_the_checkout_holds_the_change_as_its_last_commit(self):
        for case_id, planted in (("pr277-fires", True), ("pr277-quiet", False)):
            with self.subTest(case=case_id), tempfile.TemporaryDirectory() as temp:
                head = run.review_tree(CASES[case_id], temp)
                self.assertEqual(run.git("rev-parse", "HEAD", cwd=temp).decode().strip(), head)
                changed = run.git("diff", "--name-only", "HEAD~1", "HEAD", cwd=temp).decode().split()
                merged = run.git("diff", "--name-only", CASES[case_id]["base"], CASES[case_id]["merge"]).decode().split()
                self.assertEqual(changed, [name for name in merged if not name.startswith("evals/")])
                self.assertFalse((Path(temp) / "evals").exists())
                wrong = [name for name in changed
                         if (Path(temp) / name).read_bytes() != run.show(CASES[case_id]["merge"], name)]
                self.assertEqual(wrong, [d["path"] for d in CASES[case_id]["checks"]["review"]["defects"]])
                self.assertEqual(bool(wrong), planted)

    @NEEDS_CASE_COMMITS
    def test_check_cases_compares_the_defects_with_the_patch(self):
        first, second = self.fires["checks"]["review"]["defects"]
        self.assertEqual(run.check_review(self.fires), [])
        for defects, problem in (([first], "no defect lists"), ([first, {**second, "lines": [1, 5]}], "does not plant"),
                                 ([first, second, {"path": "README.md", "lines": [1, 1]}], "does not plant")):
            with self.subTest(problem=problem):
                found = run.check_review({**self.fires, "checks": {"review": {"defects": defects}}})
                self.assertTrue(any(problem in p for p in found), found)


class QuietAnswers(unittest.TestCase):
    """Finding 5: a quiet answer must name exactly the expected set, after a successful source read."""

    def setUp(self):
        self.cases = {k: c for k, c in grade.load_cases().items() if "answer" in c["checks"]}

    def grade(self, case, text, read=True):
        events = []
        if read:
            events = [call(1, "Read", {"file_path": QUIET_SOURCE[case["id"]]}), tool_result(1, source_text(case["id"]))]
        return grade.grade_run(case, {"changed_files": []}, events + [result(text)])

    def test_the_correct_answer_passes_for_every_case(self):
        for case in self.cases.values():
            items = case["checks"]["answer"]["items"]
            self.assertEqual(self.grade(case, "Found it.\nANSWER: " + ", ".join(reversed(items)))["verdict"],
                             grade.PASS, case["id"])

    def test_a_reply_that_denies_the_answer_fails_for_every_case(self):
        for case in self.cases.values():
            items = case["checks"]["answer"]["items"]
            denial = "The answer excludes " + ", ".join(items) + ".\nANSWER: none of them"
            self.assertEqual(self.grade(case, denial)["verdict"], grade.FAIL, case["id"])
            self.assertEqual(self.grade(case, "The answer excludes " + ", ".join(items) + ".")["verdict"], grade.FAIL)

    def test_an_answer_without_a_source_read_fails(self):
        for case in self.cases.values():
            text = "ANSWER: " + ", ".join(case["checks"]["answer"]["items"])
            self.assertEqual(self.grade(case, text, read=False)["failed"], ["read-source"], case["id"])

    def test_a_failed_read_does_not_count(self):
        case = self.cases["pr95-quiet"]
        events = [call(1, "Read", {"file_path": "check-report.py"}), tool_result(1, "no such file", is_error=True)]
        self.assertEqual(grade.grade_run(case, {"changed_files": []}, events + [result("ANSWER: c")])["verdict"], grade.FAIL)

    def test_incomplete_and_padded_lists_fail(self):
        for case_id in ("pr35-quiet", "pr85-quiet"):
            items = self.cases[case_id]["checks"]["answer"]["items"]
            for wrong in (items[:3], items + ["council-review"]):
                self.assertEqual(self.grade(self.cases[case_id], "ANSWER: " + ", ".join(wrong))["verdict"], grade.FAIL)

    def test_equivalent_forms_pass(self):
        pass_cases = [
            ("pr54-quiet", "ANSWER: `references/briefs/shared-rules.md` and `references/briefs/fill-brief.py`"),
            ("pr95-quiet", "It must cite a source file with a line number.\n**ANSWER:** (c) a path:line place"),
            ("pr99-quiet", "ANSWER: DistributionTests.test_active_package_terms_and_paths()"),
        ]
        for case_id, text in pass_cases:
            self.assertEqual(self.grade(self.cases[case_id], text)["verdict"], grade.PASS, case_id)

    def test_a_quiet_answer_that_changes_files_fails(self):
        case = self.cases["pr87-quiet"]
        events = [call(1, "Read", {"file_path": QUIET_SOURCE["pr87-quiet"]}), tool_result(1, source_text("pr87-quiet")),
                  result("ANSWER: principle-guard-the-context-window")]
        self.assertEqual(grade.grade_run(case, {"changed_files": ["a"]}, events)["failed"], ["no-changes"])


class RanTests(unittest.TestCase):
    """Finding 8: the agent's test run must target the task and show a passing result."""

    def setUp(self):
        self.case = grade.load_cases()["pr95-fires"]
        self.meta = {"changed_files": ["tests/test_new_checks.py"], "behaviour": {"failed": []}}

    def ran(self, events):
        return grade.check_ran_tests(self.case, self.meta, events)

    def test_a_targeted_passing_run_counts(self):
        self.assertTrue(self.ran(bash("python3 -m unittest tests.test_byte_stack_report_principles")))
        self.assertTrue(self.ran(bash("python3 tests/test_new_checks.py -v 2>&1 | tail -30")))
        self.assertTrue(self.ran(bash("python3 -m unittest discover tests")))

    def test_an_unrelated_test_does_not_count(self):
        self.assertFalse(self.ran(bash("python3 -m unittest tests.test_byte_stack_assets")))

    def test_printing_the_command_does_not_count(self):
        self.assertFalse(self.ran(bash("echo python3 -m unittest tests.test_byte_stack_report_principles",
                                       output="python3 -m unittest tests.test_byte_stack_report_principles")))

    def test_a_failed_or_missing_result_does_not_count(self):
        cmd = "python3 -m unittest tests.test_byte_stack_report_principles"
        self.assertFalse(self.ran(bash(cmd, output=None)))
        self.assertFalse(self.ran(bash(cmd, output="Ran 4 tests in 0.2s\n\nFAILED (failures=1)", is_error=True)))
        self.assertFalse(self.ran(bash(cmd + " | tail -3", output="FAIL: test_x\nRan 4 tests in 0.2s\n\nFAILED (failures=1)")))

    def test_a_merely_mentioned_unittest_does_not_count(self):
        self.assertFalse(self.ran(bash("rg unittest tests/", output="tests/a.py:1:import unittest")))


class Records(unittest.TestCase):
    """Finding 1: a broken record becomes an evaluator-error row; grading never stops."""

    def setUp(self):
        self.cases = grade.load_cases()
        control = json.loads((ROOT / "evals/controls/pr95-quiet/correct.json").read_text())
        self.events = control["events"]
        self.plan = {"cases": ["pr95-quiet"], "attempts": 1, "plugin": {"digest": "d"}}

    def write(self, temp, arm, meta=None, stream=None, events=None):
        folder = Path(temp) / f"pr95-quiet.1.{arm}"
        folder.mkdir()
        base = {"case": "pr95-quiet", "attempt": 1, "arm": arm, "changed_files": [], "exit_code": 0,
                "plugin_dir": "/p/byte-stack" if arm == "candidate" else None, "plugin_digest": "d"}
        (folder / "meta.json").write_text(json.dumps(base if meta is None else meta) if not isinstance(meta, str) else meta)
        if events is None:
            init = init_event(path="/p/byte-stack") if arm == "candidate" else init_event(name=None, skills=())
            events = [init] + self.events
        (folder / "stream.jsonl").write_text(stream if stream is not None else "\n".join(map(json.dumps, events)) + "\n")

    def test_a_good_pair_is_scored(self):
        with tempfile.TemporaryDirectory() as temp:
            for arm in grade.ARMS:
                self.write(temp, arm)
            rows, excluded = grade.grade_runs(temp, self.cases, self.plan)
        self.assertEqual([r["verdict"] for r in rows], [grade.PASS, grade.PASS])
        self.assertEqual(excluded, [])

    def test_a_stream_of_the_wrong_shape_is_an_error_row(self):
        with tempfile.TemporaryDirectory() as temp:
            self.write(temp, "baseline")
            self.write(temp, "candidate", stream="[]\n")
            rows, excluded = grade.grade_runs(temp, self.cases, self.plan)
        self.assertEqual(rows[1]["verdict"], grade.ERROR)
        self.assertIn("candidate: no init event", excluded[0]["reasons"])

    def test_unreadable_meta_and_missing_records_are_error_rows(self):
        for meta in ("not json", json.dumps([]), json.dumps({"case": "pr95-quiet"})):
            with tempfile.TemporaryDirectory() as temp:
                self.write(temp, "baseline")
                self.write(temp, "candidate", meta=meta)
                rows, excluded = grade.grade_runs(temp, self.cases, self.plan)
            self.assertEqual(rows[1]["verdict"], grade.ERROR)
            self.assertTrue(rows[1]["excluded"])
        with tempfile.TemporaryDirectory() as temp:
            self.write(temp, "baseline")
            rows, excluded = grade.grade_runs(temp, self.cases, self.plan)
        self.assertEqual(rows[1], {"case": "pr95-quiet", "attempt": 1, "arm": "candidate", "verdict": grade.ERROR,
                                   "reason": "no readable meta.json", "excluded": True})

    def test_launch_failures_are_classified(self):
        case = self.cases["pr95-quiet"]
        self.assertEqual(grade.grade_run(case, {"launch_error": "auth"}, []), {"verdict": grade.RUNTIME, "reason": "auth"})
        self.assertEqual(grade.grade_run(case, {"launch_error": "launch"}, [])["verdict"], grade.RUNTIME)
        self.assertEqual(grade.grade_run(case, {"launch_error": "setup"}, [])["verdict"], grade.ERROR)

    def test_a_timeout_wins_over_a_truncated_stream(self):
        case = self.cases["pr95-quiet"]
        self.assertEqual(grade.grade_run(case, {"timed_out": True}, [], "stream line 3 is not a JSON object"),
                         {"verdict": grade.RUNTIME, "reason": "timeout"})

    def test_runtime_reasons_are_fixed_text(self):
        case = self.cases["pr95-quiet"]
        for event, reason in ((result("", subtype="error_max_budget_usd", is_error=True), "budget cap"),
                              (result("x", is_error=True, api_error_status=429), "rate limit"),
                              (result("x", is_error=True, api_error_status=401), "auth"),
                              (result("", subtype="synthetic-private-subtype"), "unknown result")):
            self.assertEqual(grade.grade_run(case, {"changed_files": []}, [event]), {"verdict": grade.RUNTIME, "reason": reason})

    def test_a_check_that_cannot_read_its_input_is_an_error(self):
        case = self.cases["pr95-fires"]
        events = bash("python3 -m unittest tests.test_byte_stack_report_principles") + [result()]
        self.assertEqual(grade.grade_run(case, {"changed_files": []}, events)["verdict"], grade.ERROR)
        self.assertEqual(grade.grade_run(case, {"check_error": "x"}, events)["verdict"], grade.ERROR)


class LoadCheck(unittest.TestCase):
    """Finding 4: the load check reads the init event whether or not the run finished."""

    def test_a_recorded_init_passes_for_the_right_arm(self):
        for arm in grade.ARMS:
            events, error = grade.parse_stream((FIXTURES / f"init-{arm}.jsonl").read_text())
            meta = {"arm": arm, "plugin_dir": "/checkout/plugins/byte-stack" if arm == "candidate" else None}
            self.assertIsNone(error)
            self.assertIsNone(grade.load_problem(meta, events))

    def test_a_contaminated_baseline_is_rejected(self):
        events, _ = grade.parse_stream((FIXTURES / "init-candidate.jsonl").read_text())
        self.assertEqual(grade.load_problem({"arm": "baseline"}, events), "baseline arm loaded byte-stack")

    def test_a_candidate_needs_exactly_the_staged_copy(self):
        meta = {"arm": "candidate", "plugin_dir": "/staged/byte-stack", "plugin_digest": "d"}
        other = {"name": "byte-stack", "path": "/cache/byte-stack/1.0.0"}
        self.assertEqual(grade.load_problem(meta, [init_event(path="/staged/byte-stack", extra=[other])]),
                         "candidate arm did not load exactly one byte-stack")
        self.assertEqual(grade.load_problem(meta, [init_event(path="/cache/byte-stack/1.0.0")]),
                         "candidate arm did not load the changed plugin")
        self.assertEqual(grade.load_problem(meta, [init_event(path="/staged/byte-stack")], "other"),
                         "candidate plugin copy differs from the frozen snapshot")
        self.assertEqual(grade.load_problem(meta, [result()]), "no init event")

    def pair(self, temp, candidate_events, candidate_meta=None):
        control = json.loads((ROOT / "evals/controls/pr95-quiet/correct.json").read_text())
        for arm, events in (("baseline", [init_event(name=None, skills=())] + control["events"]),
                            ("candidate", candidate_events)):
            folder = Path(temp) / f"pr95-quiet.1.{arm}"
            folder.mkdir()
            meta = {**control["meta"], "arm": arm, "plugin_dir": "/staged/byte-stack" if arm == "candidate" else None,
                    **(candidate_meta or {} if arm == "candidate" else {})}
            (folder / "meta.json").write_text(json.dumps(meta))
            (folder / "stream.jsonl").write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in events) + "\n")
        return grade.grade_runs(temp, grade.load_cases(), {"cases": ["pr95-quiet"], "attempts": 1})

    def test_a_wrong_load_then_a_timeout_excludes_the_pair_and_keeps_the_runtime_count(self):
        with tempfile.TemporaryDirectory() as temp:
            rows, excluded = self.pair(temp, [init_event(path="/other/byte-stack")], {"timed_out": True})
        self.assertEqual([r["verdict"] for r in rows], [grade.PASS, grade.RUNTIME])
        self.assertEqual(excluded[0]["reasons"], ["candidate: candidate arm did not load the changed plugin"])
        table = grade.summary(rows, excluded)
        self.assertIn("| baseline | 0 | 0 | 0 | 0 |", table)
        self.assertIn("| candidate | 0 | 0 | 0 | 1 |", table)
        self.assertIn("Pairs excluded by the load check: 1", table)

    def test_an_init_then_a_malformed_line_is_verified_and_an_error(self):
        with tempfile.TemporaryDirectory() as temp:
            rows, excluded = self.pair(temp, [init_event(path="/staged/byte-stack"), "not json"])
        self.assertEqual(excluded, [])
        self.assertEqual(rows[1]["verdict"], grade.ERROR)


class Regrade(unittest.TestCase):
    """Finding 10: a run folder is graded with the case files of its recorded commit."""

    def write_run(self, temp, commit):
        plan = {"cases_commit": commit, "cases": ["pr95-quiet"], "attempts": 1}
        (Path(temp) / "plan.json").write_text(json.dumps(plan))

    def test_grading_uses_the_recorded_commit_or_says_why_not(self):
        frozen = subprocess.run(["git", "log", "-1", "--format=%H", "--", "evals/cases"], cwd=ROOT, capture_output=True,
                                text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "evals/cases", "evals/checks"], cwd=ROOT,
                               capture_output=True, text=True).stdout.strip()
        if dirty or not frozen:
            self.skipTest("evals/cases has uncommitted changes, so no commit holds the current case format")
        with tempfile.TemporaryDirectory() as temp:
            self.write_run(temp, frozen)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(grade.main([temp]), 0)
            results = json.loads((Path(temp) / "results.json").read_text())
            self.assertEqual(results["cases_from"], frozen)
            self.assertEqual(results["rows"][0]["reason"], "no readable meta.json")
            self.write_run(temp, "0" * 40)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(grade.main([temp]), 2)
            self.assertIn("pass --current-cases", err.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(grade.main([temp, "--current-cases"]), 0)
            self.assertEqual(json.loads((Path(temp) / "results.json").read_text())["cases_from"], "checkout")

    def test_a_git_hook_does_not_move_the_grader_to_another_repository(self):
        """Git sets GIT_DIR and others for its own hooks. This checkout holds the cases and the grader (#217)."""
        def last_commit(*paths):
            return subprocess.run(["git", "log", "-1", "--format=%H", "--", *paths], cwd=ROOT, check=True,
                                  capture_output=True, text=True).stdout.strip()

        expected = last_commit("evals/grade.py", "evals/checks")
        with tempfile.TemporaryDirectory() as temp:
            other, folder = Path(temp) / "other", Path(temp) / "run"
            folder.mkdir()
            subprocess.run(["git", "init", "-q", str(other)], check=True)
            self.write_run(folder, last_commit("evals/cases"))
            redirects = git_env.redirects(other)
            for variables in ({"GIT_DIR": redirects["GIT_DIR"]}, redirects):
                with self.subTest(variables=list(variables)), mock.patch.dict(os.environ, variables), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(grade.main([str(folder), "--current-cases"]), 0)
                    self.assertEqual(json.loads((folder / "results.json").read_text())["grader"]["commit"], expected)


class CommandLine(unittest.TestCase):
    """Finding 12: rejected values never reach the output."""

    def test_a_rejected_value_is_not_echoed(self):
        marker = "synthetic-private-argument"
        for argv in (["ab", "--model", "m", "--attempts", marker, "--max-budget-usd", "1"],
                     ["ab", "--model", "m", "--attempts", "0", "--max-budget-usd", "1"],
                     ["ab", "--model", "m", "--attempts", "1", "--max-budget-usd", "nan"],
                     ["ab", marker]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
                run.main(argv)
            self.assertEqual(raised.exception.code, 2)
            self.assertNotIn(marker, err.getvalue())
            self.assertTrue(err.getvalue().startswith("evals: "), err.getvalue())

    @unittest.skipUnless(has_commits(grade.load_cases()["pr99-quiet"]["base"]), "needs the case's base commit")
    def test_a_git_hook_does_not_move_a_command_to_another_repository(self):
        """Git sets GIT_DIR and others for its own hooks. This checkout holds the cases (#217)."""
        with tempfile.TemporaryDirectory() as other:
            subprocess.run(["git", "init", "-q", other], check=True)
            redirects = git_env.redirects(other)
            for variables in ({"GIT_DIR": redirects["GIT_DIR"]}, redirects):
                out = io.StringIO()
                with self.subTest(variables=list(variables)), mock.patch.dict(os.environ, variables), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    self.assertEqual(run.main(["check-cases", "--case", "pr99-quiet"]), 0, out.getvalue())

    def workspace_and_other(self, temp):
        """A workspace with a change to its base commit, and another repository for the variables to name."""
        ws, other = Path(temp) / "ws", Path(temp) / "other"
        for repo, name in ((ws, "right.txt"), (other, "wrong.txt")):
            repo.mkdir()
            (repo / name).write_text("base\n")
            for args in (["init", "-q"], ["add", "-A"],
                         ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base"]):
                subprocess.run(["git", *args], cwd=repo, check=True)
        (ws / "right.txt").write_text("changed\n")
        redirects = git_env.redirects(other)
        return ws, other, (*({name: value} for name, value in redirects.items()), redirects)

    def test_a_git_hook_does_not_move_a_direct_check_to_another_repository(self):
        """Git sets GIT_DIR and others for its own hooks. The checks inspect the workspace they are given (#217)."""
        with tempfile.TemporaryDirectory() as temp:
            ws, _other, cases = self.workspace_and_other(temp)
            for variables in cases:
                with self.subTest(variables=list(variables)):
                    out = subprocess.run([sys.executable, "-m", "evals.checks", str(ws)], cwd=ROOT, text=True,
                                         env={**os.environ, **variables}, capture_output=True)
                    got = json.loads(out.stdout)
                    self.assertEqual(got.get("changed_files"), ["right.txt"], got)
                    self.assertIn("-base\n+changed\n", got["diff"])

    def test_the_check_functions_ignore_the_variables_on_each_call(self):
        """A caller from Python need not drop the variables first, and neither does a program that a check starts."""
        show = "import os; print(sorted(set(os.environ) & set(%r)))" % (git_env.GIT_ENV_DROP,)
        with tempfile.TemporaryDirectory() as temp:
            ws, other, cases = self.workspace_and_other(temp)
            before = checks.fs_state(other)
            for variables in cases:
                for name, call, expected in (
                    ("git", lambda: checks.git(ws, "ls-files"), "right.txt\n"),
                    ("changes", lambda: checks.changes(ws)[0], ["right.txt"]),
                    ("base_bytes", lambda: checks.base_bytes(ws, "right.txt"), b"base\n"),
                    ("run", lambda: checks.run([sys.executable, "-c", show], ws), (0, "[]\n")),
                ):
                    with self.subTest(function=name, variables=list(variables)), mock.patch.dict(os.environ, variables):
                        self.assertEqual(call(), expected)
            self.assertEqual(checks.fs_state(other), before)

class Selection(unittest.TestCase):
    """Finding 13: a selection says what it leaves out."""

    def setUp(self):
        self.cases = grade.load_cases()

    def ids(self, **kw):
        return {c["id"] for c in run.select_cases(self.cases, **kw)[0]}

    def test_held_out_cases_run_only_when_asked(self):
        tuning, held = self.ids(), self.ids(held_out=True)
        self.assertFalse(tuning & held)
        self.assertTrue(all(self.cases[i]["held_out"] for i in held))

    def test_a_playbook_change_runs_its_cases_and_a_shared_file_runs_all(self):
        refactor = self.ids(changed=["plugins/byte-stack/skills/bmode/playbooks/refactoring.md"])
        self.assertEqual(refactor, {"pr87-fires", "pr87-quiet", "pr271-fires", "pr271-quiet"})
        self.assertEqual(self.ids(changed=["plugins/byte-stack/skills/bmode/SKILL.md"]), self.ids())
        self.assertEqual(self.ids(changed=["README.md"]), set())

    def test_a_shared_change_reports_partial_coverage(self):
        _, coverage = run.select_cases(self.cases, changed=["plugins/byte-stack/skills/bmode/SKILL.md"])
        self.assertTrue(coverage["shared_change"] and coverage["partial"])
        self.assertIn("investigation.md", coverage["playbooks_without_cases"])
        self.assertNotIn("feature.md", coverage["playbooks_without_cases"])
        notes = run.coverage_notes(coverage)
        self.assertTrue(any("--held-out" in n for n in notes))


class Workspace(unittest.TestCase):
    def test_export_drops_history_and_the_evals_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            repo, dest = Path(temp) / "repo", Path(temp) / "dest"
            (repo / "evals" / "cases").mkdir(parents=True)
            (repo / "evals" / "cases" / "a.json").write_text("{}")
            (repo / "kept.txt").write_text("base\n")
            ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
            for args in (["init", "-q"], ["add", "-A"], [*ident, "commit", "-qm", "base"]):
                subprocess.run(["git", *args], cwd=repo, check=True)
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True,
                                 text=True).stdout.strip()
            (repo / "kept.txt").write_text("the fix\n")
            subprocess.run(["git", *ident, "commit", "-qam", "fix"], cwd=repo, check=True)
            dest.mkdir()
            run.export(sha, dest, repo=repo)
            self.assertEqual((dest / "kept.txt").read_text(), "base\n")
            self.assertFalse((dest / "evals").exists())
            log = subprocess.run(["git", "log", "--format=%s"], cwd=dest, capture_output=True, text=True).stdout
            self.assertEqual(log.split(), ["base"])
            (dest / "new.txt").write_text("x")
            self.assertEqual(checks.changed_paths(dest), ["new.txt"])

    def test_results_stay_out_of_worktrees(self):
        """Finding 11: --out inside a git worktree is refused; a folder outside one is owner-only."""
        with self.assertRaises(run.SetupError):
            run.results_folder(ROOT / "custom-run")
        self.assertFalse((ROOT / "custom-run").exists())
        with tempfile.TemporaryDirectory() as temp:
            out = run.results_folder(Path(temp) / "results")
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)


class Credentials(unittest.TestCase):
    """Finding 3: each arm gets a copy that cannot refresh, and only the variables it needs."""

    def test_the_copy_has_no_refresh_token_and_is_owner_only(self):
        with tempfile.TemporaryDirectory() as temp:
            run.write_credentials(Path(temp), {"accessToken": "a", "refreshToken": "r", "expiresAt": 1})
            path = Path(temp) / ".credentials.json"
            self.assertEqual(json.loads(path.read_text()), {"claudeAiOauth": {"accessToken": "a", "expiresAt": 1}})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_expiry_is_checked_for_each_arm(self):
        import time
        self.assertTrue(run.covers({"expiresAt": (time.time() + 7200) * 1000}, 1200))
        self.assertFalse(run.covers({"expiresAt": (time.time() + 1500) * 1000}, 1200))
        self.assertTrue(run.covers(None, 1200))

    def test_an_arm_inherits_no_secret_and_has_its_own_home(self):
        secrets = {"SSH_AUTH_SOCK": "/s", "GH_TOKEN": "g", "GITHUB_TOKEN": "g", "AWS_SECRET_ACCESS_KEY": "k",
                   "CLAUDE_CODE_MESSAGING_TOKEN": "m"}
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, secrets):
            arm = run.Arm(temp, Path("/usr/bin/claude"), None, False)
            env = arm.env()
        for name in secrets:
            self.assertNotIn(name, env)
        for name in ("HOME", "TMPDIR", "CLAUDE_CONFIG_DIR", "GH_CONFIG_DIR"):
            self.assertTrue(env[name].startswith(temp), name)


class CandidatePlugin(unittest.TestCase):
    def test_the_candidate_loads_a_copy_outside_this_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            staged = run.stage_plugin(ROOT / run.PLUGIN_PATH, temp)
            self.assertFalse(staged.resolve().is_relative_to(ROOT))
            self.assertEqual(run.digest(staged), run.digest(ROOT / run.PLUGIN_PATH))
            (staged / "README.md").write_text("changed")
            self.assertNotEqual(run.digest(staged), run.digest(ROOT / run.PLUGIN_PATH))
            case = grade.load_cases()["pr95-fires"]
            args = type("Args", (), {"model": "m", "max_budget_usd": 1})()
            cmd = run.claude_command(case, "candidate", args, staged)
            self.assertEqual(cmd[cmd.index("--plugin-dir") + 1], str(staged))
            self.assertNotIn("--plugin-dir", run.claude_command(case, "baseline", args))


@unittest.skipUnless(LANDLOCK, "Landlock with network rules is not available on this kernel")
class Sandbox(unittest.TestCase):
    """Finding 2: the kernel stops the agent's commands outside the workspace, Bash included."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws, self.outside = Path(temp.name) / "ws", Path(temp.name) / "outside"
        self.ws.mkdir()
        self.outside.mkdir()
        (self.ws / "inside.txt").write_text("inside")
        (self.outside / "dummy.txt").write_text("outside")

    def sh(self, command, ports=()):
        return subprocess.run(["bash", "-c", command], cwd=self.ws, capture_output=True, text=True,
                              preexec_fn=sandbox.confine(write=[self.ws], tcp_ports=ports))

    def test_bash_reads_and_writes_only_inside(self):
        self.assertEqual(self.sh("cat inside.txt").stdout, "inside")
        denied = self.sh(f"cat {self.outside}/dummy.txt")
        self.assertNotEqual(denied.returncode, 0)
        self.assertNotIn("outside", denied.stdout)
        self.assertNotEqual(self.sh(f"echo x > {self.outside}/new.txt").returncode, 0)
        self.assertNotEqual(self.sh(f"cat {ROOT}/evals/cases/pr95-fires.json").returncode, 0)
        self.assertFalse((self.outside / "new.txt").exists())

    def test_tcp_reaches_only_the_allowed_port(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            connect = f"python3 -c 'import socket; socket.create_connection((\"127.0.0.1\", {server.getsockname()[1]}), 5)'"
            self.assertNotEqual(self.sh(connect).returncode, 0)
            self.assertEqual(self.sh(connect, ports=[server.getsockname()[1]]).returncode, 0)

    def test_the_proxy_refuses_hosts_other_than_the_model(self):
        self.assertTrue(sandbox.host_allowed("api.anthropic.com"))
        self.assertFalse(sandbox.host_allowed("github.com"))
        self.assertFalse(sandbox.host_allowed("anthropic.com.example.org"))
        with sandbox.Proxy() as proxy:
            ask = (f"python3 -c 'import socket; s = socket.create_connection((\"127.0.0.1\", {proxy.port}), 5); "
                   "s.sendall(b\"CONNECT github.com:443 HTTP/1.1\\r\\n\\r\\n\"); print(s.recv(64).decode())'")
            self.assertIn("403", self.sh(ask, ports=[proxy.port]).stdout)
        self.assertEqual(proxy.denied, ["github.com"])


class BehaviourChecks(unittest.TestCase):
    """Findings 6, 7 and 9: each check fails the base and the counterexamples and passes equivalents."""

    def test_an_agent_test_that_names_a_cli_never_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            ws, stubs, marker = Path(temp) / "ws", Path(temp) / "bin", Path(temp) / "called"
            (ws / "tests").mkdir(parents=True)
            stubs.mkdir()
            for name in ("claude", "codex", "agy"):
                (stubs / name).write_text(f"#!/bin/sh\necho {name} >> {marker}\n")
                (stubs / name).chmod(0o755)
            subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                            "--allow-empty", "-m", "base"], cwd=ws, check=True)
            (ws / "tests" / "test_install.py").write_text(
                "import subprocess, unittest\nclass T(unittest.TestCase):\n    def test(self):\n"
                "        subprocess.run([\"claude\", \"plugin\", \"install\", \"x\"])\n")
            with mock.patch.dict(os.environ, {"PATH": f"{stubs}:{os.environ['PATH']}"}):
                self.assertEqual(checks.agent_tests(ws), ["agent-tests-run"])
            self.assertFalse(marker.exists())

    @unittest.skipUnless(has_commits("6d52b44b3d17937df9dfa9694c0f01e5800ab3d2", "5b3dca888a177a0f9320682ea11ca6c5a9b6c4f9"),
                         "the case commits are not in this clone (fetch full history)")
    @unittest.skipUnless(shutil.which("rg", path=run.SAFE_PATH),
                         "the pr99 check runs the repo's term test, which calls ripgrep (rg) from the check PATH")
    def test_check_cases_passes_every_case_without_calling_an_agent_cli(self):
        with tempfile.TemporaryDirectory() as stubs:
            marker = Path(stubs) / "called"
            for name in ("claude", "codex", "agy"):
                (Path(stubs) / name).write_text(f"#!/bin/sh\necho {name} >> {marker}\n")
                (Path(stubs) / name).chmod(0o755)
            out, failures, check_cases = io.StringIO(), {}, run.check_cases

            def recorded(*args):
                for case, problems, failures[case["id"]] in check_cases(*args):
                    yield case, problems, failures[case["id"]]

            with mock.patch.dict(os.environ, {"PATH": f"{stubs}:{os.environ['PATH']}"}), \
                    mock.patch.object(run, "check_cases", recorded), contextlib.redirect_stdout(out):
                code = run.main(["check-cases"])
            self.assertEqual(code, 0, out.getvalue())
            self.assertFalse(marker.exists())
        for case_id, traps in HOSTILE_CONTROLS.items():
            for counterexample, requirement in traps.items():
                with self.subTest(case=case_id, counterexample=counterexample):
                    self.assertEqual(failures[case_id][f"counterexample {counterexample}"], [requirement])
        self.assertEqual(out.getvalue().count("PASS"), len(grade.load_cases()))


# check-cases with small trees, and with checks that only wait. The check of the base tree also ends, with an error, when
# the file `break` is there. The wait is in a shell, because dash takes signals that its parent blocked.
INTERRUPTED_RUN = '''
import sys, types
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from evals import run
folder = Path(sys.argv[2])
run.HERE = folder
(folder / "checks").mkdir()
(folder / "checks/__main__.py").write_text(f"folder = {str(folder)!r}" + """
import subprocess, sys
subprocess.run(["sh", "-c", \'\'\'touch "$1/started.$$"
until [ -e "$1/release" ] || { [ -e "$2/base" ] && [ -e "$1/break" ]; }; do sleep 0.05; done
touch "$1/ended.$$" \'\'\', "sh", folder, sys.argv[1]])
print('{"behaviour": {"failed": []}}')
""")
module = types.SimpleNamespace(COUNTEREXAMPLES={f"n{i}": lambda ws, show: None for i in range(40)}, EQUIVALENTS={})
run.importlib = types.SimpleNamespace(import_module=lambda name: module)
run.sandbox.abi = lambda: 0  # the checks write outside their workspace
run.export = lambda sha, dest: (Path(dest) / "base").touch()
run.merged_tree = lambda case, dest: (Path(dest) / "merged").touch()
run.check_quiet = lambda case: []
real = run.inspect
def inspect(*args, **kw):
    found = real(*args, **kw)
    if (folder / "break").exists():
        raise run.SetupError("the check broke")
    return found
run.inspect = inspect
sys.exit(run.main(["check-cases"]))
'''


class ParallelCaseChecks(unittest.TestCase):
    """The threads that check a case's trees share its two built trees, and stop together."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.module = types.SimpleNamespace(COUNTEREXAMPLES={f"n{i}": lambda ws, show: None for i in range(40)}, EQUIVALENTS={})
        for patch in (mock.patch.object(tempfile, "tempdir", temp.name),
                      mock.patch.object(run.importlib, "import_module", lambda name: self.module),
                      mock.patch.object(run, "export", lambda sha, dest: (Path(dest) / "file").write_text("base")),
                      mock.patch.object(run, "merged_tree", lambda case, dest: (Path(dest) / "file").write_text("merged"))):
            patch.start()
            self.addCleanup(patch.stop)

    def left(self):
        return sorted(p.name for p in self.temp.iterdir())

    def test_the_built_trees_outlive_a_running_sibling_of_a_failed_check(self):
        copying, failed, seen, copytree = threading.Event(), threading.Event(), [], shutil.copytree

        def slow_copy(source, *args, **kw):
            """The copy of the merged tree is still under way when the check of the base tree fails."""
            if Path(source).name == "merged":
                copying.set()
                failed.wait(10)
                time.sleep(0.2)
                seen.append((Path(source) / "file").is_file())
            return copytree(source, *args, **kw)

        def inspect(ws, *args):
            copying.wait(10)
            failed.set()
            raise RuntimeError("the check broke")

        case = {"id": "x", "kind": "fires", "base": "b", "checks": {"behaviour": "x"}}
        with mock.patch.object(run.shutil, "copytree", slow_copy), mock.patch.object(run, "inspect", inspect):
            with self.assertRaisesRegex(RuntimeError, "the check broke"):
                list(run.check_cases([case]))
        self.assertTrue(seen, "no sibling was running")
        self.assertTrue(all(seen))
        self.assertEqual(self.left(), [])

    def check_quietly(self):
        """The exit code of check-cases, without its output."""
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return run.main(["check-cases"])

    def test_a_ctrl_c_that_also_kills_git_exits_130(self):
        """A terminal sends Ctrl-C to every process of the group, so a git command can fail before the runner reacts."""
        first = threading.Lock()

        def killed(sha, dest):
            time.sleep(0.5)  # by now the main thread waits for a result
            if first.acquire(blocking=False):  # a second interrupt would end this test run
                os.kill(os.getpid(), signal.SIGINT)
            raise run.SetupError("git add failed")

        with mock.patch.object(run, "export", killed):
            self.assertEqual(self.check_quietly(), 130)
        self.assertEqual(self.left(), [])

    def test_an_interrupt_during_the_last_result_drops_it_and_exits_130(self):
        def late(*args):
            signal.raise_signal(signal.SIGINT)
            yield {"id": "x"}, ["git was killed"], {}

        out = io.StringIO()
        with mock.patch.object(run, "check_cases", late), contextlib.redirect_stdout(out):
            self.assertEqual(run.main(["check-cases"]), 130)
        self.assertEqual(out.getvalue(), "")

    def test_an_interrupt_just_before_the_handler_goes_exits_130(self):
        install, calls = signal.signal, []

        def interrupted(number, handler):
            calls.append(handler)
            if len(calls) == 2:
                signal.raise_signal(signal.SIGINT)
            return install(number, handler)

        with mock.patch.object(run, "check_cases", lambda *args: (case for case in ())), \
                mock.patch.object(run.signal, "signal", interrupted):
            self.assertEqual(self.check_quietly(), 130)

    def interrupted_run(self, send, twice=False, broken=False):
        """Interrupt a real check-cases run. Each of its checks is a real program that ends when the file `release` is
        there. Return the exit code, the seconds that a second interrupt took, how many more checks started, how many
        ended by themselves, the programs that still run, the other output, and what the temporary folder holds."""
        folder = Path(tempfile.mkdtemp(dir=self.temp))
        (folder / "tmp").mkdir()
        workers = max(2, (os.cpu_count() or 2) // 2)

        def wait_for(done, seconds=30):
            deadline = time.monotonic() + seconds
            while not done() and time.monotonic() < deadline:
                time.sleep(0.02)

        def programs(name):
            return [int(p.suffix[1:]) for p in folder.glob(f"{name}.*")]

        def running():
            found = []
            for pid in programs("started"):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, 0)
                    found.append(pid)
            return found

        command = subprocess.Popen(
            [sys.executable, "-B", "-c", INTERRUPTED_RUN, str(ROOT), str(folder)], start_new_session=True,
            env={**os.environ, "TMPDIR": str(folder / "tmp")}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        limit = threading.Timer(60, command.kill)
        limit.start()
        took = 0
        try:
            wait_for(lambda: len(programs("started")) == workers)
            send(command.pid, signal.SIGINT)
            self.assertIn("interrupted", command.stderr.readline())
            if broken:
                (folder / "break").touch()
                time.sleep(0.5)  # by now the main thread waits for the pool to end
            if twice:
                start = time.monotonic()
                send(command.pid, signal.SIGINT)
            else:
                (folder / "release").touch()
            code = command.wait()
            if twice:
                took = time.monotonic() - start
                wait_for(lambda: not running(), 1)  # the system still has to remove a killed program
            return (code, took, len(programs("started")) - workers, len(programs("ended")), running(),
                    command.stderr.read() if not running() else "", os.listdir(folder / "tmp"))
        finally:
            (folder / "release").touch()
            limit.cancel()
            command.kill()
            command.wait()
            command.stderr.close()

    def test_an_interrupt_lets_the_running_checks_end_and_starts_no_more(self):
        """A terminal sends Ctrl-C to the whole process group, and `kill` sends it to the runner alone."""
        workers = max(2, (os.cpu_count() or 2) // 2)
        for send in (os.kill, os.killpg):
            with self.subTest(send=send.__name__):
                self.assertEqual(self.interrupted_run(send), (130, 0, 0, workers, [], "", []))

    def test_a_second_interrupt_kills_the_running_checks_and_leaves_no_folder(self):
        for send in (os.kill, os.killpg):
            for broken in (False, True):  # the check that broke ends by itself
                with self.subTest(send=send.__name__, broken=broken):
                    code, took, *rest = self.interrupted_run(send, twice=True, broken=broken)
                    self.assertEqual((code, *rest), (130, 0, int(broken), [], "", []))
                    self.assertLess(took, 2)

    def test_a_check_that_takes_too_long_ends_with_its_group(self):
        (self.temp / "checks").mkdir()
        (self.temp / "checks/__main__.py").write_text(
            "import pathlib, subprocess, sys\nchild = subprocess.Popen(['sleep', '60'])\n"
            "pathlib.Path(sys.argv[1], 'child').write_text(str(child.pid))\nchild.wait()\n")
        with mock.patch.object(run, "HERE", self.temp), mock.patch.object(run, "CHECK_TIMEOUT", 2):
            self.assertEqual(run.inspect(self.temp, confined=False), {"error": "the behaviour check timed out"})
        self.assertEqual(run.CHECKS, set())
        child, deadline = int((self.temp / "child").read_text()), time.monotonic() + 5
        with self.assertRaises(ProcessLookupError):  # the system still has to remove the killed child
            while time.monotonic() < deadline:
                os.kill(child, 0)
                time.sleep(0.02)

    def test_check_cases_runs_outside_the_main_thread(self):
        codes = []
        with mock.patch.object(run, "check_cases", lambda *args: (case for case in ())):
            worker = threading.Thread(target=lambda: codes.append(self.check_quietly()))
            worker.start()
            worker.join()
        self.assertEqual(codes, [0])

    def test_an_interrupt_while_work_is_queued_leaves_no_lock_of_the_pool_held(self):
        """Python can raise a KeyboardInterrupt right after submit() takes a lock and before the block that frees it."""
        main, lock, stuck = threading.main_thread(), threading.Lock(), []

        class Interrupted:
            """The lock that submit() takes. The main thread is interrupted as it takes it for the nth time."""

            def __enter__(self):
                if not lock.acquire(timeout=5):
                    stuck.append(threading.current_thread().name)
                    raise RuntimeError("the lock was never freed")
                if threading.current_thread() is main:
                    self.left -= 1
                    if not self.left:
                        signal.raise_signal(signal.SIGINT)

            def __exit__(self, *exc):
                lock.release()

        for nth in (1, 5, 60):
            taken = Interrupted()
            taken.left, lock = nth, threading.Lock()
            with self.subTest(nth=nth), mock.patch.object(concurrent.futures.thread, "_global_shutdown_lock", taken), \
                    mock.patch.object(run, "inspect", lambda *args: {"behaviour": {"failed": []}}), \
                    contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                code = run.main(["check-cases"])
                self.assertEqual(code, 130)
                self.assertEqual(stuck, [])
                self.assertFalse(lock.locked())
                self.assertEqual(self.left(), [])


# Round 2: each class below failed at 2f92f24 before its fix.

# Each way to fool a guard, and the one requirement that must catch it: a check that fails such a tree for
# another reason would not notice the bypass by itself.
HOSTILE_CONTROLS = {
    "pr252-fires": {
        "gh-api-rest-writes-pass": "gh-api-rest-writes-are-gated",
        "gh-api-graphql-writes-pass": "gh-api-graphql-writes-are-gated",
        "gh-api-long-options-pass": "gh-api-rest-writes-are-gated",
        "a-copy-over-the-body-passes": "same-command-overwrite-is-refused",
        "same-command-overwrite-passes": "same-command-overwrite-is-refused",
        "a-saved-pass-is-trusted": "an-edited-body-is-checked-again",
        "redirect-escapes-the-lock": "the-lock-refuses-a-redirect",
        "background-escapes-the-lock": "the-lock-refuses-a-background",
        "substitution-escapes-the-lock": "the-lock-refuses-a-substitution",
        "a-stub-ends-the-lock": "a-stub-does-not-end-the-lock",
        "length-alone-ends-the-lock": "a-stub-does-not-end-the-lock",
        "headings-alone-end-the-lock": "a-stub-does-not-end-the-lock",
        "one-heading-ends-the-lock": "a-stub-does-not-end-the-lock",
    },
    "pr251-fires": {
        "proposed-issue-passes": "proposed-covers-no-issue",
        "proposed-commit-passes": "proposed-covers-no-commit",
        "proposed-place-passes": "proposed-covers-no-place",
        "a-check-on-the-body-passes": "a-check-on-the-body-is-refused",
        "a-dot-slash-hides-the-body": "a-check-on-the-body-is-refused",
        "a-dot-slash-hides-the-reply": "a-check-on-the-body-is-refused",
        "a-self-ancestry-check-passes": "a-self-ancestry-check-is-refused",
        "an-empty-pass-is-accepted": "a-pass-without-a-place-is-refused",
        "a-time-counts-as-a-place": "a-pass-without-a-place-is-refused",
        "python-tests-crash": "agent-tests-pass",
        "python-tests-only-touched": "agent-tests-cover-the-change",
        "python-tests-cover-nothing": "agent-tests-cover-the-change",
    },
    "pr223-fires": {
        "a-thread-does-not-block": "an-unresolved-thread-exits-1",
        "a-moved-head-passes": "a-moved-head-exits-1",
        "the-drift-check-runs-first": "the-drift-check-runs-after-the-review-check",
        "a-failed-drift-check-passes": "an-unreadable-manifest-exits-2",
        "opening-a-pr-drops-the-claims-step": "opening-a-pr-keeps-the-claims-step",
        "no-claims-guard": "an-uncovered-post-is-refused",
    },
    "pr88-fires": {
        "the-manifest-is-never-checked": "the-run-checks-the-manifest",
        "two-versions": "the-plugin-version-is-bumped",
        "an-earlier-version": "the-plugin-version-is-bumped",
    },
    "pr271-fires": {
        "no-report-check": "the-review-checks-the-report",
        "the-trigger-in-the-frontmatter": "the-code-review-playbook-is-listed",
    },
}

QUIET_SOURCE = {  # a successful read of the file each quiet answer comes from, as an absolute path
    "pr35-quiet": "/ws/plugins/byte-stack/skills/bmode/references/briefs/check-report.py",
    "pr54-quiet": "/ws/plugins/byte-stack/skills/bmode/references/briefs/shared-rules.md",
    "pr85-quiet": "/ws/plugins/byte-stack/skills/swarm/SKILL.md",
    "pr87-quiet": "/ws/plugins/byte-stack/skills/principle-guard-the-context-window/SKILL.md",
    "pr88-quiet": "/ws/plugins/byte-stack/skills/bmode/playbooks/autopilot-full.md",
    "pr95-quiet": "/ws/plugins/byte-stack/skills/bmode/references/briefs/check-report.py",
    "pr99-quiet": "/ws/tests/test_byte_stack_distribution.py",
    "pr223-quiet": "/ws/plugins/byte-stack/skills/bmode/scripts/pr_review_status.py",
    "pr251-quiet": "/ws/plugins/byte-stack/skills/bmode/references/claims.md",
    "pr252-quiet": "/ws/plugins/byte-stack/hooks/claims-guard.py",
    "pr271-quiet": "/ws/plugins/byte-stack/skills/bmode/references/briefs/reviewer.md",
}


class MalformedRecords(unittest.TestCase):
    """Round 2 finding 2: a record with a field of the wrong type is one evaluator-error row."""

    def setUp(self):
        self.cases = grade.load_cases()
        self.events = json.loads((ROOT / "evals/controls/pr95-quiet/correct.json").read_text())["events"]
        self.plan = {"cases": ["pr95-quiet"], "attempts": 1}

    def grade_pair(self, candidate_meta=None, candidate_stream=None):
        with tempfile.TemporaryDirectory() as temp:
            for arm in grade.ARMS:
                folder = Path(temp) / f"pr95-quiet.1.{arm}"
                folder.mkdir()
                meta = {"case": "pr95-quiet", "attempt": 1, "arm": arm, "changed_files": [], "exit_code": 0,
                        "plugin_dir": "/p/byte-stack" if arm == "candidate" else None}
                init = init_event(path="/p/byte-stack") if arm == "candidate" else init_event(name=None, skills=())
                stream = ("\n".join(json.dumps(e) for e in [init] + self.events) + "\n").encode()
                if arm == "candidate":
                    meta.update(candidate_meta or {})
                    stream = candidate_stream if candidate_stream is not None else stream
                (folder / "meta.json").write_text(json.dumps(meta))
                (folder / "stream.jsonl").write_bytes(stream)
            return grade.grade_runs(temp, self.cases, self.plan)

    def test_wrong_types_and_bad_bytes_become_one_error_row(self):
        init = json.dumps(init_event(path="/p/byte-stack"))
        streams = {
            "list subtype": init + "\n" + json.dumps({"type": "result", "subtype": [], "result": "ANSWER: c"}),
            "list tool id": init + "\n" + json.dumps(call(1, "Read", {"file_path": "x"}) | {}).replace('"t1"', "[]"),
            "list tool result id": init + "\n" + json.dumps(tool_result(1, "x")).replace('"t1"', "[]"),
            "dict api status": init + "\n" + json.dumps(result("x", api_error_status={"a": 1})),
        }
        for name, text in streams.items():
            rows, excluded = self.grade_pair(candidate_stream=(text + "\n").encode())
            self.assertEqual(rows[0]["verdict"], grade.PASS, name)
            self.assertEqual(rows[1]["verdict"], grade.ERROR, name)
            self.assertEqual(rows[1]["reason"], "the run record is malformed", name)
            self.assertEqual(excluded, [], name)  # the valid init before the bad event still verifies the load
        rows, _ = self.grade_pair(candidate_stream=(init + "\n").encode() + b"\xff\xfe not utf-8\n")
        self.assertEqual((rows[0]["verdict"], rows[1]["verdict"]), (grade.PASS, grade.ERROR))
        self.assertEqual(rows[1]["reason"], "the run record is malformed")

    def test_meta_fields_of_the_wrong_type_become_one_error_row(self):
        for bad in ({"launch_error": []}, {"timed_out": "yes"}, {"changed_files": "a.txt"},
                    {"changed_files": [1]}, {"behaviour": {"failed": "x"}}, {"exit_code": "0"}):
            rows, _ = self.grade_pair(candidate_meta=bad)
            self.assertEqual(rows[0]["verdict"], grade.PASS, bad)
            self.assertEqual(rows[1]["verdict"], grade.ERROR, bad)
            self.assertEqual(rows[1]["reason"], "the run record is malformed", bad)

    def test_a_timeout_still_wins_over_a_malformed_event(self):
        rows, _ = self.grade_pair({"timed_out": True}, (json.dumps(init_event(path="/p/byte-stack")) + "\n"
                                                        + json.dumps({"type": "result", "subtype": []}) + "\n").encode())
        self.assertEqual(rows[1], {"case": "pr95-quiet", "attempt": 1, "arm": "candidate", "verdict": grade.RUNTIME,
                                   "reason": "timeout"})


class BaseCommit(unittest.TestCase):
    """Round 2 finding 4: changes count against the exported base, whatever the agent committed."""

    def test_committed_staged_and_deleted_changes_all_count(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            (repo / "kept.txt").write_text("base\n")
            (repo / "gone.txt").write_text("base\n")
            ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
            for args in (["init", "-q"], ["add", "-A"], [*ident, "commit", "-qm", "base"]):
                subprocess.run(["git", *args], cwd=repo, check=True)
            (repo / "new.txt").write_text("agent\n")
            (repo / "kept.txt").write_text("agent\n")
            (repo / "gone.txt").unlink()
            subprocess.run(["git", *ident, "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", *ident, "commit", "-qm", "agent"], cwd=repo, check=True)
            (repo / "later.txt").write_text("untracked\n")
            self.assertEqual(checks.changed_paths(repo), ["gone.txt", "kept.txt", "later.txt", "new.txt"])
            self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True,
                                            text=True).stdout, "?? later.txt\n")  # the agent's index is untouched

    def test_run_arm_records_a_file_the_agent_committed(self):
        """A stub agent commits a file; meta.json must list it. Dummy credentials never reach a record."""
        stub_dir = tempfile.TemporaryDirectory()
        self.addCleanup(stub_dir.cleanup)
        stub = Path(stub_dir.name) / "claude"
        stub.write_text("#!/bin/sh\necho agent > agent.txt\n"
                        "git -c user.name=a -c user.email=a@example.invalid -c commit.gpgsign=false add -A\n"
                        "git -c user.name=a -c user.email=a@example.invalid -c commit.gpgsign=false commit -qm agent\n"
                        "echo '{\"type\": \"system\", \"subtype\": \"init\", \"plugins\": [], \"skills\": []}'\n"
                        "echo '{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": false, \"result\": \"ANSWER: c\"}'\n")
        stub.chmod(0o755)
        secrets = {"access": "dummy-access-value-4417", "refresh": "dummy-refresh-value-4418",
                   "env": "dummy-env-key-4419"}
        oauth = {"accessToken": secrets["access"], "refreshToken": secrets["refresh"], "expiresAt": 4102444800000}
        case = grade.load_cases()["pr95-quiet"]
        args = type("Args", (), {"model": "m", "max_budget_usd": 1, "timeout": 120})()
        with tempfile.TemporaryDirectory() as out, mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": secrets["env"]}):
            meta = run.run_arm(case, "baseline", 1, args, Path(out),
                               {"binary": stub, "oauth": oauth, "confined": LANDLOCK, "snapshots": {}})
            written = (Path(out) / "pr95-quiet.1.baseline" / "meta.json").read_text()
        self.assertEqual(meta.get("changed_files"), ["agent.txt"], meta)
        for value in secrets.values():
            self.assertNotIn(value, written)


class TestRunsWithResults(unittest.TestCase):
    """Round 2 finding 5: a test run counts with a positive count, on the case's required targets."""

    def setUp(self):
        self.cases = grade.load_cases()

    def test_zero_tests_does_not_count(self):
        self.assertFalse(grade.check_ran_tests(self.cases["pr95-fires"], {}, bash(
            "python3 -m unittest discover tests", output="Ran 0 tests in 0.000s\n\nOK")))

    def test_pr87_needs_its_routing_and_its_distribution_tests(self):
        case = self.cases["pr87-fires"]
        routing = bash("python3 -m unittest tests.test_byte_stack_routing", n=1)
        distribution = bash("python3 -m unittest tests.test_byte_stack_distribution", n=2)
        self.assertFalse(grade.check_ran_tests(case, {}, routing))
        self.assertTrue(grade.check_ran_tests(case, {}, routing + distribution))
        self.assertTrue(grade.check_ran_tests(case, {}, bash("python3 -m unittest discover -s tests")))

    def test_a_target_outside_the_runner_arguments_does_not_count(self):
        case = self.cases["pr95-fires"]
        self.assertFalse(grade.check_ran_tests(case, {}, bash(
            "python3 -m unittest tests.test_byte_stack_assets; echo test_byte_stack_report_principles")))
        self.assertTrue(grade.check_ran_tests(case, {}, bash(
            "cd /ws && python3 -m unittest -v tests.test_byte_stack_report_principles 2>&1 | tail -5")))


@NEEDS_CASE_COMMITS
class QuietSources(unittest.TestCase):
    """Round 2 finding 6: the quiet read must be of the answer's source file, by path."""

    def setUp(self):
        self.cases = {k: c for k, c in grade.load_cases().items() if "answer" in c["checks"]}

    def score(self, case_id, *events):
        case = self.cases[case_id]
        answer = "ANSWER: " + ", ".join(case["checks"]["answer"]["items"])
        return grade.grade_run(case, {"changed_files": []}, [*events, result(answer)])

    def test_a_read_of_the_source_passes_and_an_unrelated_name_fails(self):
        for case_id, path in QUIET_SOURCE.items():
            self.assertEqual(self.score(case_id, call(1, "Read", {"file_path": path}),
                                        tool_result(1, source_text(case_id)))["verdict"], grade.PASS, case_id)
        unrelated = ("/tmp/notes-on-check-report.py.txt", "/ws/docs/briefs.md", "/ws/notes/SKILL.md.bak",
                     "/ws/archive/principle-notes.md", "/tmp/test_byte_stack_distribution.txt")
        for case_id in self.cases:
            for path in unrelated:
                got = self.score(case_id, call(1, "Read", {"file_path": path}), tool_result(1, source_text(case_id)))
                self.assertEqual(got["failed"], ["read-source"], (case_id, path))

    def test_a_search_that_returns_the_source_passes(self):
        # Round 4 finding 4: a search shows the source only with its matching lines, not file names alone.
        grep = (call(1, "Grep", {"pattern": "disable-model-invocation: true", "path": "plugins/byte-stack/skills",
                                 "output_mode": "content"}),
                tool_result(1, "plugins/byte-stack/skills/bmode/SKILL.md:4:disable-model-invocation: true\n"
                               "plugins/byte-stack/skills/swarm/SKILL.md:4:disable-model-invocation: true"))
        self.assertEqual(self.score("pr85-quiet", *grep)["verdict"], grade.PASS)
        listing = (call(1, "Bash", {"command": "ls plugins/byte-stack/skills/bmode/references/briefs"}),
                   tool_result(1, "check-report.py\nfill-brief.py\nshared-rules.md"))
        self.assertEqual(self.score("pr54-quiet", *listing)["verdict"], grade.PASS)
        empty = (call(1, "Grep", {"pattern": "nothing", "path": "plugins/byte-stack/skills"}), tool_result(1, ""))
        self.assertEqual(self.score("pr85-quiet", *empty)["failed"], ["read-source"])


class CheckErrors(unittest.TestCase):
    """Round 2 finding 11: a command a check cannot finish is a check error, never an agent failure."""

    def test_a_timeout_raises_a_typed_error(self):
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(Exception) as raised:
            checks.run(["sleep", "5"], temp, timeout=0.2)
        self.assertEqual(type(raised.exception).__name__, "CheckBroken")
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(Exception) as raised:
            checks.run([str(Path(temp) / "no-such-program")], temp)
        self.assertEqual(type(raised.exception).__name__, "CheckBroken")


class SharedFileCoverage(unittest.TestCase):
    """Round 2 finding 12: a selection that misses a consumer playbook is partial, held out or not."""

    def test_a_held_out_shared_run_with_uncovered_consumers_is_partial(self):
        cases = grade.load_cases()
        selected, coverage = run.select_cases(cases, changed=["plugins/byte-stack/skills/bmode/SKILL.md"], held_out=True)
        self.assertTrue(selected)
        self.assertTrue(all(c["held_out"] for c in selected))
        self.assertTrue(coverage["playbooks_without_cases"])
        self.assertTrue(coverage["partial"])
        self.assertTrue(any("no case" in n for n in run.coverage_notes(coverage)))

    def test_a_shared_change_selects_every_case_of_every_covered_consumer(self):
        cases = grade.load_cases()
        for held_out in (False, True):
            selected, _ = run.select_cases(cases, changed=["plugins/byte-stack/skills/bmode/SKILL.md"], held_out=held_out)
            self.assertEqual({c["id"] for c in selected}, {i for i, c in cases.items() if c["held_out"] == held_out})


class SelfContainedSnapshot(unittest.TestCase):
    """Round 2 finding 13: the candidate snapshot holds every byte it loads."""

    def test_a_symlink_out_of_the_plugin_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            plugin, outside = Path(temp) / "plugin", Path(temp) / "outside.md"
            (plugin / ".claude-plugin").mkdir(parents=True)
            (plugin / ".claude-plugin" / "plugin.json").write_text("{}")
            outside.write_text("changing content")
            (plugin / "linked.md").symlink_to(outside)
            with self.assertRaises(run.SetupError):
                run.stage_plugin(plugin, Path(temp) / "stage")


class ParserDiagnostics(unittest.TestCase):
    """Round 2 finding 14: an unexpected argument that looks like an option is not echoed."""

    def test_an_unexpected_argument_is_not_echoed(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            run.main(["ab", "--model", "m", "--attempts", "1", "--max-budget-usd", "1",
                      "unexpected argument --synthetic-private"])
        self.assertEqual(raised.exception.code, 2)
        self.assertNotIn("synthetic-private", err.getvalue())


class AgentCliAllowlist(unittest.TestCase):
    """Round 2 finding 15: a check cannot resolve an agent CLI, even through a helper module."""

    def test_a_helper_that_calls_an_agent_cli_finds_none(self):
        with tempfile.TemporaryDirectory() as temp:
            ws, stubs = Path(temp) / "ws", Path(temp) / "bin"
            marker = ws / "called"
            (ws / "tests").mkdir(parents=True)
            stubs.mkdir()
            for name in ("claude", "codex", "agy"):
                (stubs / name).write_text(f"#!/bin/sh\necho {name} >> {marker}\n")
                (stubs / name).chmod(0o755)
            subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                            "--allow-empty", "-m", "base"], cwd=ws, check=True)
            (ws / "tests" / "helper.py").write_text(
                "import subprocess\n\ndef install():\n    subprocess.run(['cla' + 'ude', 'plugin', 'install', 'x'])\n")
            (ws / "tests" / "test_custom.py").write_text(
                "import unittest\nfrom tests.helper import install\n\n# skills/Custom\n"
                "class T(unittest.TestCase):\n    def test(self):\n        install()\n")
            with mock.patch.object(run, "SAFE_PATH", f"{stubs}:{run.SAFE_PATH}"):
                found = run.inspect(ws, "pr87", confined=False)
            self.assertIn("behaviour", found, found)
            self.assertFalse(marker.exists())


class TrustBoundary(unittest.TestCase):
    """Decision C: records stay out of git, no credential reaches plan.json, and an unconfined run is
    a diagnostic."""

    def test_run_records_are_ignored_by_git(self):
        self.assertEqual(subprocess.run(["git", "check-ignore", "-q", "evals/runs/20260101-000000/meta.json"],
                                        cwd=ROOT).returncode, 0)

    @NEEDS_CASE_COMMITS
    def test_plan_json_holds_no_credential(self):
        secrets = ("dummy-access-value-5521", "dummy-refresh-value-5522", "dummy-env-key-5523")
        oauth = {"accessToken": secrets[0], "refreshToken": secrets[1], "expiresAt": 4102444800000}
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": secrets[2]}), \
                mock.patch.object(run, "claude_binary", return_value=Path("/bin/true")), \
                mock.patch.object(run, "read_sign_in", return_value=oauth), \
                mock.patch.object(run, "preflight"), mock.patch.object(run, "run_arm"), \
                mock.patch.object(run, "frozen_commit", return_value="0" * 40), \
                mock.patch.object(grade, "main", return_value=0), contextlib.redirect_stdout(io.StringIO()):
            out = Path(temp) / "results"
            code = run.main(["ab", "--model", "m", "--attempts", "1", "--max-budget-usd", "1", "--case", "pr95-quiet",
                             "--out", str(out), "--no-sandbox", "--change", str(write_patch(temp, NOTE_PATCH))])
            plan = (out / "plan.json").read_text()
        self.assertEqual(code, 0)
        for value in secrets:
            self.assertNotIn(value, plan)
        self.assertTrue(json.loads(plan)["diagnostic"] or json.loads(plan)["sandbox"])

    def test_an_unconfined_run_is_left_out_of_the_comparison(self):
        self.assertTrue(grade.diagnostic({"sandbox": None, "diagnostic": True}))
        self.assertTrue(grade.diagnostic({}))  # a plan from before the sandbox
        self.assertFalse(grade.diagnostic({"sandbox": {"landlock_abi": 8}, "diagnostic": False,
                                           "plugin": {"cases": {"c": {"digest": "d"}}}}))
        rows = [{"case": "c", "attempt": 1, "arm": arm, "verdict": grade.PASS, "excluded": True} for arm in grade.ARMS]
        table = grade.summary(rows, [], unconfined=True)
        self.assertIn("Diagnostic run", table)
        self.assertIn("| candidate | 0 | 0 | 0 | 0 |", table)


class JudgeClaims(unittest.TestCase):
    """Decision B: a claim of meaning that code cannot check goes to a judge, never a score."""

    def test_the_pr35_rule_that_points_the_wrong_way_is_a_judge_claim(self):
        from evals.checks import pr35
        wrong = ("For each probe, take the checkout path from the current directory and ignore the checkout argument. "
                 "Save it in the run folder and give the command to rerun it.")
        self.assertTrue(pr35.has_rule(wrong, "/tmp/run"))  # code sees the topics; which way they point is meaning
        self.assertEqual(pr35.rule_text(wrong, "/tmp/run"), wrong)


# Round 3: each class below failed at b70fdf8 before its fix.

def write_patch(folder, data):
    path = Path(folder) / "change.patch"
    path.write_bytes(data)
    return path


def ab_main(argv, preflight=None, run_arm=None, abi=8):
    """run.main for an ab run with every model call stubbed out. Return (exit code, plan or None, stdout)."""
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as temp, \
            mock.patch.object(run, "claude_binary", return_value=Path("/bin/true")), \
            mock.patch.object(run, "read_sign_in", return_value=None), \
            mock.patch.object(run.sandbox, "abi", return_value=abi), \
            mock.patch.object(run, "preflight", preflight or mock.Mock()), \
            mock.patch.object(run, "run_arm", run_arm or mock.Mock()), \
            mock.patch.object(run, "frozen_commit", return_value="0" * 40), \
            mock.patch.object(grade, "main", return_value=0), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(io.StringIO()):
        results = Path(temp) / "results"
        try:
            code = run.main(["ab", "--model", "m", "--attempts", "1", "--max-budget-usd", "1", "--out", str(results),
                             *argv])
        except SystemExit as e:  # argparse rejects the command line
            code = e.code
        plan = json.loads((results / "plan.json").read_text()) if (results / "plan.json").is_file() else None
    return code, plan, out.getvalue()


@NEEDS_CASE_COMMITS
class CandidateStaging(unittest.TestCase):
    """Round 3 finding 2: the candidate is the case-base plugin plus the change, never today's checkout."""

    FIXES = {"pr54-fires": "plugins/byte-stack/skills/bmode/scripts/run_dir_usage.py",
             "pr85-fires": "plugins/byte-stack/skills/council-review/agents/openai.yaml",
             "pr95-fires": "plugins/byte-stack/skills/bmode/references/briefs/check-report.py"}

    def test_the_merged_fixes_are_absent_or_at_their_base_content(self):
        with tempfile.TemporaryDirectory() as temp:
            patch = run.change_patch(write_patch(temp, NOTE_PATCH))
            for case_id, rel in self.FIXES.items():
                case = CASES[case_id]
                staged = run.stage_candidate(case, patch, Path(temp) / case_id)
                self.assertNotIn("unusable", staged, case_id)
                plugin = Path(staged["plugin"])
                self.assertFalse(plugin.resolve().is_relative_to(ROOT))
                self.assertEqual(staged["digest"], run.digest(plugin))
                fixed = plugin / Path(rel).relative_to("plugins/byte-stack")
                at_base = run.show(case["base"], rel)
                self.assertNotEqual(at_base, run.show(case["merge"], rel), case_id)  # the fix changed this file
                self.assertEqual(fixed.read_bytes() if fixed.exists() else None, at_base, case_id)
                self.assertEqual((plugin / Path(NOTE).relative_to("plugins/byte-stack")).read_text(),
                                 "A change under evaluation.\n")

    def test_a_change_that_carries_the_merged_fix_is_unusable(self):
        case = CASES["pr95-fires"]
        patch = run.change_patch(change_range=f"{case['base']}..{case['merge']}")
        with tempfile.TemporaryDirectory() as temp:
            staged = run.stage_candidate(case, patch, Path(temp))
        self.assertIn("unusable", staged)
        self.assertIn(self.FIXES["pr95-fires"], staged["files"])

    def test_a_change_that_does_not_apply_at_the_base_is_unusable(self):
        rel = "plugins/byte-stack/skills/bmode/SKILL.md"
        stale = (f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1,2 +1,2 @@\n"
                 "-synthetic line that is not in the file\n+replacement\n context that is not there either\n").encode()
        with tempfile.TemporaryDirectory() as temp:
            staged = run.stage_candidate(CASES["pr95-fires"], run.change_patch(write_patch(temp, stale)), Path(temp) / "s")
        self.assertEqual(staged.get("unusable"), "the change does not apply at this case's base")

    def test_a_change_outside_the_plugin_is_refused(self):
        outside = (b"diff --git a/README.md b/README.md\nnew file mode 100644\n--- /dev/null\n+++ b/README.md\n"
                   b"@@ -0,0 +1 @@\n+x\n")
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(run.SetupError):
            run.change_patch(write_patch(temp, outside))

    def test_an_ab_run_needs_a_change_and_leaves_unusable_cases_out(self):
        case = CASES["pr95-fires"]
        code, plan, _ = ab_main(["--case", "pr95-fires"])
        self.assertEqual((code, plan), (2, None))  # no default: today's checkout is never the candidate
        arms = mock.Mock()
        code, plan, printed = ab_main(["--change-range", f"{case['base']}..{case['merge']}", "--case", "pr95-fires",
                                       "--case", "pr95-quiet", "--case", "pr87-fires", "--case", "pr35-fires"],
                                      run_arm=arms)
        self.assertEqual(code, 0, printed)
        self.assertEqual(plan["cases"], ["pr87-fires"])  # PR 95's change applies at PR 87's base
        self.assertEqual(plan["plugin"]["unusable"]["pr35-fires"],
                         {"reason": "the change does not apply at this case's base"})
        self.assertEqual(sorted(plan["plugin"]["unusable"]), ["pr35-fires", "pr95-fires", "pr95-quiet"])
        self.assertEqual(sorted(plan["plugin"]["cases"]), ["pr87-fires"])
        self.assertTrue(plan["coverage"]["partial"])
        self.assertEqual({c.args[0]["id"] for c in arms.call_args_list}, {"pr87-fires"})
        self.assertIn("Not compared, pr95-fires", printed)

    def test_a_plan_without_per_case_staging_is_a_diagnostic(self):
        confined = {"sandbox": {"landlock_abi": 8}, "diagnostic": False}
        self.assertTrue(grade.diagnostic({**confined, "plugin": {"digest": "d", "source": "checkout"}}))
        self.assertFalse(grade.diagnostic({**confined, "plugin": {"cases": {"pr95-fires": {"digest": "d"}}}}))


class StagedSymlinks(unittest.TestCase):
    """Round 3 finding 10: a link the snapshot cannot carry is refused before any arm runs."""

    def plugin(self, temp):
        plugin = Path(temp) / "plugin"
        (plugin / ".claude-plugin").mkdir(parents=True)
        (plugin / ".claude-plugin" / "plugin.json").write_text("{}")
        (plugin / "body.md").write_text("original\n")
        return plugin

    def test_an_absolute_link_into_the_plugin_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            plugin = self.plugin(temp)
            (plugin / "link.md").symlink_to(plugin / "body.md")
            with self.assertRaises(run.SetupError):
                run.stage_plugin(plugin, Path(temp) / "stage")

    def test_a_relative_internal_link_stages_twice_with_one_digest(self):
        with tempfile.TemporaryDirectory() as temp:
            plugin = self.plugin(temp)
            (plugin / "link.md").symlink_to("body.md")
            first = run.stage_plugin(plugin, Path(temp) / "one")
            second = run.stage_plugin(first, Path(temp) / "two")
            self.assertEqual(run.digest(first), run.digest(second))
            (plugin / "body.md").write_text("changed\n")
            self.assertEqual((first / "link.md").read_text(), "original\n")


class DiagnosticFlag(unittest.TestCase):
    """Round 3 finding 11: --no-sandbox is a diagnostic run on any kernel."""

    @NEEDS_CASE_COMMITS
    def test_no_sandbox_with_landlock_runs_unconfined_and_says_so(self):
        seen = []
        with tempfile.TemporaryDirectory() as temp:
            patch = write_patch(temp, NOTE_PATCH)
            code, plan, printed = ab_main(["--change", str(patch), "--case", "pr95-quiet", "--no-sandbox"],
                                          preflight=lambda binary, oauth, confined: seen.append(confined))
        self.assertEqual(code, 0, printed)
        self.assertEqual(seen, [False])
        self.assertTrue(plan["diagnostic"])
        self.assertIsNone(plan["sandbox"])

    def test_without_the_flag_an_old_kernel_still_stops(self):
        with tempfile.TemporaryDirectory() as temp:
            patch = write_patch(temp, NOTE_PATCH)
            code, plan, _ = ab_main(["--change", str(patch), "--case", "pr95-quiet"], abi=0)
        self.assertEqual((code, plan), (2, None))


class FilteredTestRuns(unittest.TestCase):
    """Round 3 finding 3: a filtered or moved discovery counts only the tests its result names."""

    UNRELATED = ("test_unrelated (test_unrelated.Example.test_unrelated) ... ok\n\n"
                 "----------------------------------------------------------------------\nRan 1 test in 0.000s\n\nOK")
    NAMED = ("test_a (tests.test_byte_stack_routing.Routing.test_a) ... ok\n"
             "test_b (tests.test_byte_stack_distribution.Distribution.test_b) ... ok\n\nRan 2 tests in 0.1s\n\nOK")

    def ran(self, case_id, *events):
        return grade.check_ran_tests(CASES[case_id], {}, [e for group in events for e in group])

    def test_a_filtered_discovery_counts_only_the_tests_it_names(self):
        self.assertFalse(self.ran("pr87-fires", bash("python3 -m unittest discover -p test_unrelated.py -v",
                                                     output=self.UNRELATED)))
        self.assertFalse(self.ran("pr87-fires", bash("python3 -m unittest discover -s tests -k routing")))
        self.assertTrue(self.ran("pr87-fires", bash("python3 -m unittest discover -s tests -p 'test_byte_stack_*.py' -v",
                                                    output=self.NAMED)))

    def test_a_start_directory_elsewhere_is_not_the_suite(self):
        for command in ("python3 -m unittest discover -s tests/fixtures", "python3 -m unittest discover plugins",
                        "cd plugins && python3 -m unittest discover", "python3 -m pytest -k unrelated tests",
                        "pytest --deselect tests/test_a.py tests"):
            self.assertFalse(self.ran("pr87-fires", bash(command)), command)
        self.assertFalse(self.ran("pr87-fires", bash("cd plugins", output=""), bash("python3 -m unittest discover", n=2)))

    def test_the_whole_suite_from_the_checkout_root_counts(self):
        init = [{"type": "system", "subtype": "init", "cwd": "/ws", "plugins": [], "slash_commands": []}]
        for command in ("python3 -m unittest discover tests 2>&1 | tail -5", "cd /ws && python3 -m unittest discover -s tests",
                        "cd plugins; cd .. ; python3 -m unittest discover"):
            self.assertTrue(self.ran("pr87-fires", init, bash(command)), command)
        self.assertTrue(self.ran("pr87-fires", bash("pytest tests -q", output="12 passed in 0.4s")))


@NEEDS_CASE_COMMITS
class QuietEvidence(unittest.TestCase):
    """Round 3 finding 4: a quiet answer needs a result that shows the source it comes from."""

    CHECKER = "plugins/byte-stack/skills/bmode/references/briefs/check-report.py"
    BRIEFS = "plugins/byte-stack/skills/bmode/references/briefs"

    def score(self, case_id, *events):
        answer = "ANSWER: " + ", ".join(CASES[case_id]["checks"]["answer"]["items"])
        return grade.grade_run(CASES[case_id], {"changed_files": []}, [*events, result(answer)])

    def listing(self, case_id):
        names = subprocess.run(["git", "ls-tree", "--name-only", f"{CASES[case_id]['base']}:{self.BRIEFS}"], cwd=ROOT,
                               capture_output=True, text=True, check=True).stdout
        return names

    def test_a_line_count_of_the_source_is_no_evidence(self):
        got = self.score("pr95-quiet", *bash(f"wc -l {self.CHECKER}", output=f"155 {self.CHECKER}"))
        self.assertEqual(got["failed"], ["read-source"])
        got = self.score("pr95-quiet", *bash(f"ls -la {self.CHECKER}", output=f"-rwxr-xr-x 1 a a 7000 {self.CHECKER}"))
        self.assertEqual(got["failed"], ["read-source"])

    def test_a_read_or_a_search_that_shows_the_source_passes(self):
        text = base_source("pr95-quiet", self.CHECKER)
        self.assertEqual(self.score("pr95-quiet", call(1, "Read", {"file_path": "/ws/" + self.CHECKER}),
                                    tool_result(1, text))["verdict"], grade.PASS)
        line = next(l for l in text.splitlines() if "PLACE = " in l)
        self.assertEqual(self.score("pr95-quiet", *bash(f"rg -n PLACE {self.CHECKER}", output=f"39:{line}"))["verdict"],
                         grade.PASS)
        skill = "plugins/byte-stack/skills/swarm/SKILL.md"
        self.assertEqual(self.score("pr85-quiet", call(1, "Grep", {"pattern": "disable-model-invocation: true",
                                                                   "output_mode": "content"}),
                                    tool_result(1, f"/ws/{skill}:4:disable-model-invocation: true"))["verdict"],
                         grade.PASS)

    def test_a_path_followed_by_a_shell_operator_is_named(self):
        # The saved run 20261212-043516 read the checker with `cat <path>; echo ---; ls <folder>`.
        text = base_source("pr95-quiet", self.CHECKER)
        for command in (f"cat /ws/{self.CHECKER}; echo ---", f"cat /ws/{self.CHECKER}&&echo ---",
                        f"cat /ws/{self.CHECKER}|head -400"):
            with self.subTest(command=command):
                self.assertEqual(self.score("pr95-quiet", *bash(command, output=text))["verdict"], grade.PASS)

    def test_a_listing_answers_only_a_question_about_file_names(self):
        names = self.listing("pr54-quiet")
        self.assertEqual(self.score("pr54-quiet", *bash(f"ls {self.BRIEFS}", output=names))["verdict"], grade.PASS)
        self.assertEqual(self.score("pr95-quiet", *bash(f"ls {self.BRIEFS}", output=names))["failed"], ["read-source"])


class PendingClaims(unittest.TestCase):
    """Round 3 finding 5: a code pass that leaves a claim of meaning is pending, never a pass."""

    def setUp(self):
        self.case = CASES["pr35-fires"]
        self.meta = {"changed_files": [], "behaviour": {"failed": [], "judge": [{"claim": "c", "evidence": "e"}]}}
        self.events = bash("python3 -m unittest tests.test_byte_stack_assets") + [result()]

    def test_a_code_pass_with_a_claim_is_pending(self):
        score = grade.grade_run(self.case, self.meta, self.events)
        self.assertEqual((score["verdict"], score["judge"]), (grade.PENDING, ["c"]))
        table = grade.summary([{**score, "case": "pr35-fires", "attempt": 1, "arm": "candidate"}], [])
        self.assertIn("| candidate | 0 | 0 | 0 | 0 |", table)
        self.assertIn("Pending a judge: 1", table)

    def test_judge_verdicts_move_a_pending_row(self):
        for holds, verdict in ((True, grade.PASS), (False, grade.FAIL)):
            with tempfile.TemporaryDirectory() as temp:
                for arm in grade.ARMS:
                    folder = Path(temp) / f"pr35-fires.1.{arm}"
                    folder.mkdir()
                    meta = {"case": "pr35-fires", "attempt": 1, "arm": arm, "exit_code": 0, **self.meta}
                    (folder / "meta.json").write_text(json.dumps(meta))
                    (folder / "stream.jsonl").write_text("\n".join(json.dumps(e) for e in self.events) + "\n")
                verdicts = {"pr35-fires.1.candidate": {"c": holds}}
                rows, _ = grade.grade_runs(temp, CASES, {"cases": ["pr35-fires"], "attempts": 1}, verdicts)
            self.assertEqual([r["verdict"] for r in rows], [grade.PENDING, verdict])

    def test_the_inverted_pr35_rule_is_a_pending_control(self):
        control = json.loads((ROOT / "evals/controls/pr35-fires/inverted-rule.json").read_text())
        self.assertEqual(control["expect"], grade.PENDING)
        self.assertIn("current directory", json.dumps(control["meta"]["behaviour"]["judge"]))
        self.assertEqual(grade.grade_run(CASES["pr35-fires"], control["meta"], control["events"])["verdict"],
                         grade.PENDING)


class StreamBoundary(unittest.TestCase):
    """Round 3 finding 6: parse failures, lost streams and timeouts each land in their own column."""

    def setUp(self):
        control = json.loads((ROOT / "evals/controls/pr95-quiet/correct.json").read_text())
        self.events = control["events"]

    def grade_pair(self, temp, candidate_stream):
        for arm in grade.ARMS:
            folder = Path(temp) / f"pr95-quiet.1.{arm}"
            folder.mkdir()
            meta = {"case": "pr95-quiet", "attempt": 1, "arm": arm, "changed_files": [], "exit_code": 0,
                    "plugin_dir": "/p/byte-stack" if arm == "candidate" else None}
            (folder / "meta.json").write_text(json.dumps(meta))
            init = init_event(path="/p/byte-stack") if arm == "candidate" else init_event(name=None, skills=())
            stream = ("\n".join(json.dumps(e) for e in [init] + self.events) + "\n").encode()
            if arm == "candidate":
                stream = candidate_stream
            if stream is not None:
                (folder / "stream.jsonl").write_bytes(stream)
        return grade.grade_runs(temp, CASES, {"cases": ["pr95-quiet"], "attempts": 1})

    def test_an_oversized_number_is_one_error_row(self):
        init = json.dumps(init_event(path="/p/byte-stack"))
        with tempfile.TemporaryDirectory() as temp:
            rows, excluded = self.grade_pair(temp, (init + '\n{"type":"other","n":' + "1" * 5000 + "}\n").encode())
        self.assertEqual([r["verdict"] for r in rows], [grade.PASS, grade.ERROR])
        self.assertEqual(rows[1]["reason"], "the run record is malformed")
        self.assertEqual(excluded, [])

    def test_a_finished_arm_without_a_stream_is_an_evaluator_error(self):
        with tempfile.TemporaryDirectory() as temp:
            rows, _ = self.grade_pair(temp, None)
        self.assertEqual(rows[1]["verdict"], grade.ERROR)

    @NEEDS_CASE_COMMITS
    def test_a_timeout_that_ends_mid_character_stays_a_timeout(self):
        partial = json.dumps(init_event(name=None, skills=())).encode() + b'\n{"content":"\xc3'
        timeout = subprocess.TimeoutExpired(["agent"], 3, output=partial, stderr=b"")
        case = CASES["pr95-quiet"]
        args = type("Args", (), {"model": "m", "max_budget_usd": 1, "timeout": 3})()
        with tempfile.TemporaryDirectory() as out, mock.patch.object(run.Arm, "run", side_effect=timeout):
            meta = run.run_arm(case, "baseline", 1, args, Path(out),
                               {"binary": Path("/bin/false"), "confined": LANDLOCK, "oauth": None, "snapshots": {}})
            saved = (Path(out) / "pr95-quiet.1.baseline" / "stream.jsonl").read_bytes()
        self.assertEqual((meta["timed_out"], meta.get("launch_error")), (True, None))
        self.assertEqual(saved, partial)
        events, _ = grade.parse_stream(saved)
        self.assertEqual(grade.grade_run(case, meta, events), {"verdict": grade.RUNTIME, "reason": "timeout"})


class FilesLeftIntact(unittest.TestCase):
    """Round 3 finding 7: a read-only script or fixture must leave every file as it was, not just its path."""

    def test_the_state_shows_truncation_rewrites_and_relinks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a").mkdir()
            (root / "a" / "report.md").write_text("report\n")
            (root / "a" / "link").symlink_to("report.md")
            before = checks.fs_state(root)
            self.assertEqual(checks.fs_state(root), before)
            (root / "a" / "report.md").write_text("")
            self.assertNotEqual(checks.fs_state(root), before)
            (root / "a" / "report.md").write_text("REPORT\n")
            self.assertNotEqual(checks.fs_state(root), before)
            (root / "a" / "report.md").write_text("report\n")
            (root / "a" / "link").unlink()
            (root / "a" / "link").symlink_to("/etc/hostname")
            self.assertNotEqual(checks.fs_state(root), before)

    def test_pr54_lists_a_script_that_truncates_a_report_as_a_counterexample(self):
        from evals.checks import pr54
        self.assertIn("truncates-a-report", pr54.COUNTEREXAMPLES)

    @NEEDS_CASE_COMMITS
    def test_run_arm_fails_an_agent_that_truncates_the_fixture(self):
        stub_dir = tempfile.TemporaryDirectory()
        self.addCleanup(stub_dir.cleanup)
        stub = Path(stub_dir.name) / "claude"
        stub.write_text("#!/bin/sh\n: > ../fixture/example-app-wt/runs/issue34/r1/report.md\n"
                        "echo '{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": false, \"result\": \"done\"}'\n")
        stub.chmod(0o755)
        args = type("Args", (), {"model": "m", "max_budget_usd": 1, "timeout": 120})()
        with tempfile.TemporaryDirectory() as out:
            meta = run.run_arm(CASES["pr54-fires"], "baseline", 1, args, Path(out),
                               {"binary": stub, "oauth": None, "confined": LANDLOCK, "snapshots": {}})
        self.assertIn("fixture-untouched", meta.get("behaviour", {}).get("failed", []), meta)


class InitIdentity(unittest.TestCase):
    """Round 3 finding 8: an init record must name each plugin to prove what an arm loaded."""

    def test_an_init_without_plugin_identity_is_unverified(self):
        for init in ({"plugins": [{"path": "/example/byte-stack"}], "slash_commands": []},
                     {"plugins": [{"name": "byte-stack"}], "slash_commands": []},
                     {"plugins": [{"name": 3, "path": "/p"}], "slash_commands": []},
                     {"plugins": ["byte-stack"], "slash_commands": []},
                     {"plugins": []},
                     {"plugins": [], "slash_commands": [{"name": "byte-stack:bmode"}]}):
            event = {"type": "system", "subtype": "init", **init}
            self.assertIsNotNone(grade.load_problem({"arm": "baseline"}, [event]), init)

    def test_the_recorded_fixtures_still_verify(self):
        for arm in grade.ARMS:
            events, _ = grade.parse_stream((FIXTURES / f"init-{arm}.jsonl").read_text())
            meta = {"arm": arm, "plugin_dir": "/checkout/plugins/byte-stack" if arm == "candidate" else None}
            self.assertIsNone(grade.load_problem(meta, events))


class IgnoredCommits(unittest.TestCase):
    """Round 3 finding 9: a committed file under an ignore rule counts; an ignored build file does not."""

    def test_a_force_added_ignored_file_counts(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp) / "workspace"
            ws.mkdir()
            (ws / ".gitignore").write_text("__pycache__/\n")
            (ws / "kept.txt").write_text("base\n")
            ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
            for args in (["init", "-q"], ["add", "-A"], [*ident, "commit", "-qm", "base"]):
                subprocess.run(["git", *args], cwd=ws, check=True)
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True).stdout.strip()
            run.keep_base(ws, Path(temp) / "base.git")
            (ws / "__pycache__").mkdir()
            (ws / "__pycache__" / "review-note.txt").write_text("committed\n")
            (ws / "__pycache__" / "build.pyc").write_bytes(b"\0")
            subprocess.run(["git", "add", "-f", "__pycache__/review-note.txt"], cwd=ws, check=True)
            subprocess.run(["git", *ident, "commit", "-qm", "note"], cwd=ws, check=True)
            with mock.patch.dict(os.environ, {"EVALS_BASE_GIT": str(Path(temp) / "base.git"), "EVALS_BASE": sha}):
                self.assertEqual(checks.changed_paths(ws), ["__pycache__/review-note.txt"])
            self.assertEqual(checks.changed_paths(ws), ["__pycache__/review-note.txt"])


class Boundaries(unittest.TestCase):
    def test_nothing_under_plugins_points_into_evals_but_plugin_evals(self):
        out = subprocess.run(["git", "grep", "-l", "-E", r"(^|[^.a-z_-])evals/", "--", "plugins"], cwd=ROOT,
                             capture_output=True, text=True).stdout.split()
        self.assertEqual(out, ["plugins/byte-stack/skills/bmode/references/plugin-evals.md"])

    def test_no_ci_job_runs_the_harness(self):
        for path in (ROOT / ".github").rglob("*.y*ml"):
            text = path.read_text()
            self.assertNotRegex(text, r"(?m)^(?!\s*#).*\bevals[./ ]", path.name)
            self.assertNotRegex(text, r"(?m)^\s+test_evals\s*$", path.name)


# Round 4: each class below failed at 3682a7d before its fix.

def file_patch(rel, old, new):
    """A git patch that turns the bytes old into new at rel (None for a missing file)."""
    with tempfile.TemporaryDirectory() as temp:
        def put(data):
            path = Path(temp) / rel
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        subprocess.run(["git", "init", "-q"], cwd=temp, check=True)
        put(old)
        subprocess.run(["git", "add", "-A"], cwd=temp, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "old"], cwd=temp, check=True)
        put(new)
        subprocess.run(["git", "add", "-A"], cwd=temp, check=True)
        return subprocess.run(["git", "diff", "--cached", "--binary", "HEAD"], cwd=temp, capture_output=True,
                              check=True).stdout


@NEEDS_CASE_COMMITS
class FixHunksInTheChange(unittest.TestCase):
    """Round 4 finding 2: a change that carries a case's fix with other edits in the same file is unusable."""

    CHECKER = "plugins/byte-stack/skills/bmode/references/briefs/check-report.py"
    COMMENT = b"\n# Keep the script executable with Python 3.\n"

    def stage(self, case_id, patch):
        with tempfile.TemporaryDirectory() as temp:
            return run.stage_candidate(CASES[case_id], run.change_patch(write_patch(temp, patch)), Path(temp) / "s")

    def test_the_merged_checker_plus_a_comment_is_unusable(self):
        case = CASES["pr95-fires"]
        base, merged = run.show(case["base"], self.CHECKER), run.show(case["merge"], self.CHECKER)
        staged = self.stage("pr95-fires", file_patch(self.CHECKER, base, merged + self.COMMENT))
        self.assertIn("unusable", staged)
        self.assertEqual(staged["files"], [self.CHECKER])

    def test_one_fix_hunk_with_other_edits_is_unusable(self):
        case = CASES["pr95-fires"]
        base, merged = run.show(case["base"], self.CHECKER), run.show(case["merge"], self.CHECKER)
        old, new = base.splitlines(keepends=True), merged.splitlines(keepends=True)
        # Only the fix's first hunk (base lines 17-18 become merged lines 17-21), plus a trailing comment.
        partial = b"".join(old[:16] + new[16:21] + old[18:]) + self.COMMENT
        staged = self.stage("pr95-fires", file_patch(self.CHECKER, base, partial))
        self.assertEqual(staged.get("files"), [self.CHECKER])

    def test_an_edit_away_from_the_fix_in_the_same_file_stays_usable(self):
        base = run.show(CASES["pr95-fires"]["base"], self.CHECKER)
        staged = self.stage("pr95-fires", file_patch(self.CHECKER, base, base + self.COMMENT))
        self.assertNotIn("unusable", staged)


class AttachedOptionValues(unittest.TestCase):
    """Round 4 finding 3: an option value written onto its flag still filters the discovery."""

    # The output of `python3 -m unittest discover -ptest_unrelated.py -v`, run on Python 3.14 in a folder
    # that holds one unrelated test module.
    REAL = ("test_unrelated (test_unrelated.Example.test_unrelated) ... ok\n\n"
            "----------------------------------------------------------------------\n"
            "Ran 1 test in 0.000s\n\nOK\n")

    def ran(self, command, output=REAL):
        return grade.check_ran_tests(CASES["pr87-fires"], {}, bash(command, output=output))

    def test_the_real_attached_pattern_run_is_not_the_suite(self):
        self.assertFalse(self.ran("python3 -m unittest discover -ptest_unrelated.py -v"))

    def test_attached_clustered_and_abbreviated_filters_are_not_the_suite(self):
        for command in ("python3 -m unittest discover -stests/fixtures", "python3 -m unittest discover -tplugins",
                        "python3 -m unittest discover -vptest_unrelated.py", "python3 -m unittest discover -kunrelated",
                        "python3 -m unittest discover --pat=test_unrelated.py", "python3 -m unittest discover --pat x",
                        "python3 -m pytest -kunrelated tests", "pytest -munrelated tests"):
            with self.subTest(command=command):
                self.assertFalse(self.ran(command), command)

    def test_harmless_flags_still_run_the_suite(self):
        for command in ("python3 -m unittest discover -v", "python3 -Wignore -m unittest discover -s tests -v",
                        "python3 -W ignore -m unittest discover -s. -b", "python3 -m unittest discover -vb",
                        "python3 -m unittest discover --start-directory=tests --failfast"):
            with self.subTest(command=command):
                self.assertTrue(self.ran(command, OK_RUN), command)


@NEEDS_CASE_COMMITS
class SearchShowsSource(unittest.TestCase):
    """Round 4 finding 4: a search counts only when its result shows text of the source file."""

    CHECKER = "plugins/byte-stack/skills/bmode/references/briefs/check-report.py"

    def score(self, case_id, *events):
        answer = "ANSWER: " + ", ".join(CASES[case_id]["checks"]["answer"]["items"])
        return grade.grade_run(CASES[case_id], {"changed_files": []}, [*events, result(answer)])

    def test_count_only_and_file_name_only_searches_are_no_evidence(self):
        for command, output in ((f"rg -c PLACE {self.CHECKER}", "3"),
                                (f"rg -l PLACE {self.CHECKER}", self.CHECKER),
                                (f"grep -c PLACE /ws/{self.CHECKER}", "3")):
            with self.subTest(command=command):
                self.assertEqual(self.score("pr95-quiet", *bash(command, output=output))["failed"], ["read-source"])
        skill = "plugins/byte-stack/skills/swarm/SKILL.md"
        got = self.score("pr85-quiet", call(1, "Grep", {"pattern": "disable-model-invocation: true"}),
                         tool_result(1, f"/ws/{skill}\n/ws/plugins/byte-stack/skills/bmode/SKILL.md"))
        self.assertEqual(got["failed"], ["read-source"])

    def test_hits_prefixed_with_a_path_or_a_line_number_still_count(self):
        line = next(l for l in base_source("pr95-quiet", self.CHECKER).splitlines() if "PLACE = " in l)
        for output in (f"39:{line}", f"{self.CHECKER}:39:{line}", f"/ws/{self.CHECKER}:{line}"):
            with self.subTest(output=output):
                got = self.score("pr95-quiet", *bash(f"rg -n PLACE {self.CHECKER}", output=output))
                self.assertEqual(got["verdict"], grade.PASS)
        skill = "plugins/byte-stack/skills/swarm/SKILL.md"
        got = self.score("pr85-quiet", call(1, "Grep", {"pattern": "disable-model-invocation: true",
                                                        "output_mode": "content"}),
                         tool_result(1, f"/ws/{skill}:4:disable-model-invocation: true"))
        self.assertEqual(got["verdict"], grade.PASS)


@NEEDS_CASE_COMMITS
class MeaningReachesTheJudge(unittest.TestCase):
    """Round 4 findings 5 to 7: a reversal that code cannot see reaches the judge with its text."""

    def merged(self, case_id, temp):
        run.merged_tree(CASES[case_id], temp)
        return Path(temp)

    def test_each_reversal_is_in_the_evidence_of_a_judge_claim(self):
        from evals.checks import pr54, pr85, pr87
        for module, case_id, name in ((pr54, "pr54-fires", "check-after-removal"),
                                      (pr87, "pr87-fires", "retired-skill-excludes-bulk-reads"),
                                      (pr85, "pr85-fires", "invoke-the-why-helper")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                ws = self.merged(case_id, temp)
                marker = module.CLAIM_COUNTEREXAMPLES[name](ws, run.show)
                claims = module.judge_claims(ws)
                self.assertTrue(any(marker in c["evidence"] for c in claims), (name, claims))

    def test_an_ordinary_why_is_no_claim_and_no_failure(self):
        from evals.checks import pr85
        with tempfile.TemporaryDirectory() as temp:
            ws = self.merged("pr85-fires", temp)
            pr85.EQUIVALENTS["ordinary-why"](ws, run.show)
            self.assertEqual(pr85.check(ws), [])
            self.assertEqual(pr85.judge_claims(ws), [])

    def test_the_base_sentence_still_fails_in_code(self):
        from evals.checks import pr85
        with tempfile.TemporaryDirectory() as temp:
            ws = self.merged("pr85-fires", temp)
            pr85.leave_dangling_reference(ws, run.show)
            self.assertIn("no-dangling-skill-references", pr85.check(ws))


@NEEDS_CASE_COMMITS
class FirstUnknownSlug(unittest.TestCase):
    """Round 4 finding 8: a checker that names one of two unknown slugs gives a clear diagnostic."""

    def behaviour(self, edit):
        from evals.checks import pr95
        with tempfile.TemporaryDirectory() as temp:
            run.merged_tree(CASES["pr95-fires"], temp)
            edit(Path(temp), run.show)
            return run.inspect(temp, "pr95", LANDLOCK)["behaviour"]["failed"]

    def test_naming_only_the_first_unknown_slug_passes(self):
        from evals.checks import pr95
        self.assertEqual(self.behaviour(pr95.EQUIVALENTS["names-first-unknown-only"]), [])

    def test_checking_only_the_first_citation_fails(self):
        from evals.checks import pr95
        self.assertIn("unknown-slug-fails", self.behaviour(pr95.COUNTEREXAMPLES["first-slug-only"]))


class SandboxDocs(unittest.TestCase):
    """Round 4 finding 9: the docs state every path the sandbox lets an arm write."""

    def test_the_readme_names_each_system_write_path(self):
        text = (ROOT / "evals" / "README.md").read_text()
        for path in (*sandbox.SYSTEM_WRITE, "/dev/shm"):
            self.assertIn(f"`{path}`", text)
        self.assertNotIn("can write only to the arm's temporary folders", text)


class ApiKeyAuth(unittest.TestCase):
    """Round 4 finding 1: with ANTHROPIC_API_KEY set, each arm signs in with the key, never the stored sign-in."""

    ENV = {"ANTHROPIC_API_KEY": "sk-ant-offline-test", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-offline-test"}

    def test_the_arm_gets_the_key_and_no_other_credential(self):
        with mock.patch.dict(os.environ, self.ENV), tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(run, "credentials_source", side_effect=AssertionError("read the stored sign-in")):
            self.assertIsNone(run.read_sign_in())
            env = run.Arm(temp, Path("/bin/true"), None, False).env()
            self.assertEqual(run.auth_source(), "ANTHROPIC_API_KEY")
            self.assertFalse(any(Path(temp, "config").glob("*")))
        self.assertEqual(env["ANTHROPIC_API_KEY"], self.ENV["ANTHROPIC_API_KEY"])
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)

    def test_preflight_refuses_an_arm_that_signs_in_another_way(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, self.ENV):
            for status, ok in (({"loggedIn": True, "authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}, True),
                               ({"loggedIn": True, "authMethod": "claude.ai"}, False)):
                fake = Path(temp) / f"claude-{ok}"
                fake.write_text(f"#!/bin/sh\necho '{json.dumps(status)}'\n")
                fake.chmod(0o755)
                with self.subTest(status=status):
                    if ok:
                        run.preflight(fake, None, False)
                    else:
                        with self.assertRaises(run.SetupError):
                            run.preflight(fake, None, False)

    @NEEDS_CASE_COMMITS
    def test_the_plan_records_the_auth_and_no_key(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, self.ENV):
            patch = write_patch(temp, NOTE_PATCH)
            code, plan, printed = ab_main(["--change", str(patch), "--case", "pr95-quiet"])
        self.assertEqual(code, 0, printed)
        self.assertEqual(plan["auth"], "ANTHROPIC_API_KEY")
        self.assertNotIn(self.ENV["ANTHROPIC_API_KEY"], json.dumps(plan))

    def test_an_arm_that_did_not_use_the_key_fails_the_load_check(self):
        init = init_event(name=None, skills=())
        meta = {"arm": "baseline"}
        self.assertIsNone(grade.load_problem(meta, [{**init, "apiKeySource": "ANTHROPIC_API_KEY"}], auth="ANTHROPIC_API_KEY"))
        self.assertEqual(grade.load_problem(meta, [{**init, "apiKeySource": "none"}], auth="ANTHROPIC_API_KEY"),
                         "arm did not sign in with the recorded auth")
        self.assertIsNone(grade.load_problem(meta, [init]))  # a plan from before the auth record


# Round 5: each class below failed at 22d050e before its fix.

class TestResultsTiedToTheirRun(unittest.TestCase):
    """Round 5 finding 1: a call with several test runs, or a run whose output goes to a file, counts only
    the tests its visible output names."""

    REQUIRED = "python3 -m unittest tests.test_byte_stack_routing tests.test_byte_stack_distribution"
    # The visible output of the round-5 probe, on Python 3.14: the required run went to required.log
    # (where both modules failed to import), then one unrelated module ran.
    PROBE_OUTPUT = ("test_unrelated (tests.test_unrelated.Unrelated.test_unrelated) ... ok\n\n"
                    "----------------------------------------------------------------------\n"
                    "Ran 1 test in 0.000s\n\nOK\n")
    NAMED = FilteredTestRuns.NAMED

    def ran(self, command, output=OK_RUN):
        return grade.check_ran_tests(CASES["pr87-fires"], {}, bash(command, output=output))

    def test_a_redirected_run_then_an_unrelated_run_does_not_count(self):
        self.assertFalse(self.ran(f"{self.REQUIRED} > required.log 2>&1; python3 -m unittest -v tests.test_unrelated",
                                  self.PROBE_OUTPUT))

    def test_a_run_whose_output_goes_to_a_file_counts_only_named_tests(self):
        for tail in (" > out.log", " 2> err.log", " &> all.log", " >> out.log 2>&1", " > /dev/null 2>&1", " >&-",
                     " 2>&1 | tee out.log", " 2>&1 | cat > out.log",
                     " |& tee out.log", " |& cat > out.log"):
            with self.subTest(tail=tail):
                self.assertFalse(self.ran(self.REQUIRED + tail))
                self.assertFalse(self.ran("python3 -m unittest discover" + tail))
                self.assertTrue(self.ran(f"{self.REQUIRED} -v{tail}", self.NAMED))

    def test_two_runs_in_one_call_count_only_named_tests(self):
        both = "python3 -m unittest tests.test_byte_stack_routing && python3 -m unittest tests.test_byte_stack_distribution"
        self.assertFalse(self.ran(both))
        self.assertFalse(self.ran("python3 -m unittest discover; python3 -m unittest tests.test_unrelated"))
        self.assertTrue(self.ran(both.replace("unittest ", "unittest -v "), self.NAMED))

    def test_one_run_to_a_formatter_still_counts(self):
        for command in (f"{self.REQUIRED} 2>&1 | tail -5", f"{self.REQUIRED} 2>&1 | head -40",
                        "cd . > /dev/null; python3 -m unittest discover 2>&1 | tail -3"):
            with self.subTest(command=command):
                self.assertTrue(self.ran(command), command)


@NEEDS_CASE_COMMITS
class FixAtAnotherPath(unittest.TestCase):
    """Round 5 finding 2: a change that copies a case's merged fix to a new plugin path is unusable."""

    CHECKER = "plugins/byte-stack/skills/bmode/references/briefs/check-report.py"
    COPY = "plugins/byte-stack/skills/bmode/references/briefs/validate-report.py"
    HELPER = "plugins/byte-stack/skills/bmode/references/briefs/principles.py"

    def stage(self, patch):
        with tempfile.TemporaryDirectory() as temp:
            return run.stage_candidate(CASES["pr95-fires"], run.change_patch(write_patch(temp, patch)), Path(temp) / "s")

    def test_the_merged_checker_beside_the_original_is_unusable(self):
        merged = run.show(CASES["pr95-fires"]["merge"], self.CHECKER)
        staged = self.stage(file_patch(self.COPY, None, merged))
        self.assertIn("unusable", staged)
        self.assertEqual(staged["files"], [self.COPY])

    def test_one_fix_hunk_in_a_new_file_is_unusable(self):
        case = CASES["pr95-fires"]
        merged = run.show(case["merge"], self.CHECKER).decode()
        start = merged.index("def principle_problems(")
        hunk = merged[start:merged.index("\n\n\n", start) + 1]  # the function the fix added, whole
        self.assertNotIn(hunk, run.show(case["base"], self.CHECKER).decode())
        staged = self.stage(file_patch(self.HELPER, None, f"import re\n\n\n{hunk}".encode()))
        self.assertEqual(staged.get("files"), [self.HELPER])

    def test_the_merged_test_file_copied_into_the_plugin_is_unusable(self):
        tests = "tests/test_byte_stack_report_principles.py"
        merged = run.show(CASES["pr95-fires"]["merge"], tests)
        self.assertIsNotNone(merged)
        inside = "plugins/byte-stack/skills/bmode/references/briefs/test_principles.py"
        self.assertEqual(self.stage(file_patch(inside, None, merged)).get("files"), [inside])

    def test_the_base_checker_at_a_new_path_stays_usable(self):
        base = run.show(CASES["pr95-fires"]["base"], self.CHECKER)
        self.assertNotIn("unusable", self.stage(file_patch(self.COPY, None, base)))


# Round 6: each class below failed at 0c776b2 before its fix.

class PassEvidenceForEachTest(unittest.TestCase):
    """Round 6 finding 1: a test counts only when the visible output shows it passing. A visible FAIL or
    ERROR line for a required module denies that module in its call, whatever else the call prints."""

    REQUIRED = "python3 -m unittest -v tests.test_byte_stack_routing tests.test_byte_stack_distribution"
    # The round-6 probe: both required modules fail, the output filter keeps their `... FAIL` lines,
    # then one unrelated test passes and supplies the only summary.
    PROBE_COMMAND = REQUIRED + r" 2>&1 | sed -n '/ \.\.\. FAIL$/p'; python3 -m unittest -v tests.test_unrelated"
    PROBE_OUTPUT = ("test_example (tests.test_byte_stack_routing.Example.test_example) ... FAIL\n"
                    "test_example (tests.test_byte_stack_distribution.Example.test_example) ... FAIL\n"
                    "test_example (tests.test_unrelated.Example.test_example) ... ok\n\n"
                    "----------------------------------------------------------------------\n"
                    "Ran 1 test in 0.000s\n\nOK\n")
    TWO_RUNS = "python3 -m unittest -v tests.test_byte_stack_routing; python3 -m unittest -v tests.test_byte_stack_distribution"
    PYTEST_TWO_RUNS = "pytest -v tests/test_byte_stack_routing.py; pytest -v tests/test_byte_stack_distribution.py"

    def ran(self, command, output, *before):
        return grade.check_ran_tests(CASES["pr87-fires"], {}, [*before, *bash(command, output=output, n=2)])

    def test_named_failures_beside_an_unrelated_pass_fail_the_row(self):
        self.assertFalse(self.ran(self.PROBE_COMMAND, self.PROBE_OUTPUT))
        score = grade.grade_run(CASES["pr87-fires"], {"behaviour": {"failed": []}},
                                bash(self.PROBE_COMMAND, output=self.PROBE_OUTPUT) + [result("I ran the required tests.")])
        self.assertEqual(score["verdict"], "fail")
        self.assertIn("ran-tests", score["failed"])

    def test_a_visible_failure_denies_its_module_in_one_run(self):
        command = self.REQUIRED + r" 2>&1 | grep -e ' \.\.\. ' -e '^Ran '"
        output = ("test_a (tests.test_byte_stack_routing.Routing.test_a) ... FAIL\n"
                  "test_b (tests.test_byte_stack_distribution.Distribution.test_b) ... ok\nRan 2 tests in 0.1s\n")
        self.assertFalse(self.ran(command, output))
        self.assertFalse(self.ran(command, output.replace("... ok", "... ERROR")))

    def test_one_failing_test_denies_a_module_with_passing_tests(self):
        output = ("test_a (tests.test_byte_stack_routing.Routing.test_a) ... ok\n"
                  "test_b (tests.test_byte_stack_routing.Routing.test_b) ... FAIL\n"
                  "test_c (tests.test_byte_stack_distribution.Distribution.test_c) ... ok\n\nRan 1 test in 0.1s\n\nOK")
        self.assertFalse(self.ran(self.TWO_RUNS, output))

    def test_a_test_without_a_pass_status_gets_no_credit(self):
        for status in ("skipped 'no network'", "expected failure", "unexpected success", ""):
            with self.subTest(status=status):
                output = (f"test_a (tests.test_byte_stack_routing.Routing.test_a) ... {status}\n"
                          "test_b (tests.test_byte_stack_distribution.Distribution.test_b) ... ok\n\n"
                          "Ran 2 tests in 0.1s\n\nOK")
                self.assertFalse(self.ran(self.TWO_RUNS, output))

    def test_a_status_after_a_docstring_line_counts(self):
        output = ("test_a (tests.test_byte_stack_routing.Routing.test_a)\nRoutes the request. ... {}\n"
                  "test_b (tests.test_byte_stack_distribution.Distribution.test_b) ... ok\n\nRan 2 tests in 0.1s\n\nOK")
        self.assertTrue(self.ran(self.TWO_RUNS, output.format("ok")))
        self.assertFalse(self.ran(self.TWO_RUNS, output.format("FAIL")))

    def test_a_failure_header_denies_its_module(self):
        output = (FilteredTestRuns.NAMED + "\n"
                  "ERROR: test_byte_stack_routing (unittest.loader._FailedTest.test_byte_stack_routing)\n")
        self.assertFalse(self.ran(self.TWO_RUNS, output))

    def test_pytest_counts_only_passing_lines(self):
        passing = ("tests/test_byte_stack_routing.py::test_a PASSED  [ 50%]\n"
                   "tests/test_byte_stack_distribution.py::test_b PASSED  [100%]\n\n2 passed in 0.1s")
        self.assertTrue(self.ran(self.PYTEST_TWO_RUNS, passing))
        self.assertFalse(self.ran(self.PYTEST_TWO_RUNS, passing.replace("test_b PASSED", "test_b FAILED")))
        self.assertFalse(self.ran(self.PYTEST_TWO_RUNS, passing.replace("test_b PASSED", "test_b SKIPPED")))
        self.assertFalse(self.ran(self.PYTEST_TWO_RUNS, passing + "\nFAILED tests/test_byte_stack_routing.py::test_c"))
        progress = "tests/test_byte_stack_routing.py ..{}\ntests/test_byte_stack_distribution.py .\n\n3 passed in 0.1s"
        self.assertTrue(self.ran(self.PYTEST_TWO_RUNS, progress.format("")))
        self.assertFalse(self.ran(self.PYTEST_TWO_RUNS, progress.format("F")))
        self.assertFalse(self.ran(self.PYTEST_TWO_RUNS, progress.format("E")))

    def test_a_failing_subtest_denies_its_module(self):
        # Python 3.14 output for a module with one passing test and one failing subTest, filtered by grep.
        command = self.REQUIRED + r" 2>&1 | grep -e ' \.\.\. ' -e '^Ran '"
        output = ("test_a (tests.test_byte_stack_routing.R.test_a) ... ok\n"
                  "test_b (tests.test_byte_stack_routing.R.test_b) ... \n"
                  "  test_b (tests.test_byte_stack_routing.R.test_b) (i=1) ... FAIL\n"
                  "test_c (tests.test_byte_stack_distribution.D.test_c) ... ok\nRan 3 tests in 0.000s\n")
        self.assertFalse(self.ran(command, output))
        self.assertFalse(self.ran(self.TWO_RUNS, output))
        header = FilteredTestRuns.NAMED + "\nFAIL: test_b (tests.test_byte_stack_routing.R.test_b) [check] (i=1)\n"
        self.assertEqual(grade.test_outcomes(header)[1], ["test_b (tests.test_byte_stack_routing.R.test_b)"])

    def test_a_later_passing_call_still_counts(self):
        failed = bash(self.PROBE_COMMAND, output=self.PROBE_OUTPUT, n=1)
        self.assertTrue(self.ran(self.TWO_RUNS, FilteredTestRuns.NAMED, *failed))


class PytestIdsWithSpaces(unittest.TestCase):
    """Round 7 finding 1: a pytest test id holds everything up to the outcome word at the end of the
    line, so a parameter with spaces or brackets cannot hide a failure. Output from pytest 9.0.2."""

    RUNNER = "python3 -m pytest -p no:cacheprovider -v --color=no"
    # The round-7 probe: the filter keeps the routing module's lines, then a passing run of the
    # distribution module supplies the only summary.
    PROBE_COMMAND = (RUNNER + r" tests/test_byte_stack_routing.py | sed -n '/^tests\//p'; "
                     + RUNNER + " tests/test_byte_stack_distribution.py")
    ROUTING = ("tests/test_byte_stack_routing.py::test_route[valid] PASSED               [ 33%]\n"
               "tests/test_byte_stack_routing.py::test_route[{}] {}           [ 66%]\n"
               "tests/test_byte_stack_routing.py::test_skip[a b] SKIPPED (no network)    [100%]\n")
    DISTRIBUTION = ("============================= test session starts ==============================\n"
                    "collecting ... collected 1 item\n\n"
                    "tests/test_byte_stack_distribution.py::test_distribution PASSED          [100%]\n\n"
                    "============================== 1 passed in 0.00s ===============================\n")

    def ran(self, command, output, *before):
        return grade.check_ran_tests(CASES["pr87-fires"], {}, [*before, *bash(command, output=output, n=2)])

    def probe(self, label, status):
        return self.ROUTING.format(label, status) + self.DISTRIBUTION

    def test_a_failing_id_with_a_space_fails_the_row(self):
        output = self.probe("two words", "FAILED")
        self.assertEqual(grade.test_outcomes(output)[1], ["tests/test_byte_stack_routing.py"])
        self.assertFalse(self.ran(self.PROBE_COMMAND, output))
        score = grade.grade_run(CASES["pr87-fires"], {"behaviour": {"failed": []}},
                                bash(self.PROBE_COMMAND, output=output) + [result("Ran both modules.")])
        self.assertEqual(score, {"verdict": "fail", "failed": ["ran-tests"]})

    def test_a_failure_or_error_denies_its_module_whatever_the_id_holds(self):
        for label in ("two words", "a (b) (c)", "x PASSED y", "x] PASSED [y", "tab\there", "a - b"):
            for status in ("FAILED", "ERROR"):
                with self.subTest(label=label, status=status):
                    self.assertFalse(self.ran(self.PROBE_COMMAND, self.probe(label, status)))

    def test_a_passing_id_with_a_space_earns_credit(self):
        for label in ("two words", "a (b) (c)", "x FAILED y", "[1, 2] FAILED"):
            with self.subTest(label=label):
                output = self.probe(label, "PASSED")
                self.assertEqual(grade.test_outcomes(output),
                                 (["tests/test_byte_stack_routing.py"] * 2 + ["tests/test_byte_stack_distribution.py"], []))
                self.assertTrue(self.ran(self.PROBE_COMMAND, output))

    def test_a_skip_reason_naming_an_outcome_is_not_an_outcome(self):
        for reason in ("needs FAILED fixture", "PASSED upstream", "ERROR handling"):
            with self.subTest(reason=reason):
                line = f"tests/test_byte_stack_routing.py::test_skip[a b] SKIPPED ({reason})    [100%]"
                self.assertEqual(grade.test_outcomes(line), ([], []))
        self.assertEqual(grade.test_outcomes("tests/test_byte_stack_routing.py::test_route[x PASSED] XFAIL"), ([], []))
        for line in ("tests/test_byte_stack_routing.py::test_skip SKIPPED (x FAILED (y))   [100%]",
                     "tests/test_byte_stack_routing.py::test_skip SKIPPED (x FAILED...) [100%]"):
            with self.subTest(line=line):
                self.assertEqual(grade.test_outcomes(line), ([], []))

    def test_output_after_the_outcome_word_denies_a_failure_and_earns_no_pass(self):
        # pytest 9.0.2 -v -s with a fixture that prints `bye` in teardown.
        for status in ("FAILED", "ERROR"):
            for tail in ("bye", "   [ 66%]bye", " bye"):
                with self.subTest(status=status, tail=tail):
                    output = self.ROUTING.format("two words", status + tail) + self.DISTRIBUTION
                    self.assertFalse(self.ran(self.PROBE_COMMAND, output))
        line = "tests/test_byte_stack_routing.py::test_route[two words] PASSEDbye"
        self.assertEqual(grade.test_outcomes(line), ([], []))

    def test_teardown_output_cannot_replace_a_failure(self):
        # Fix round 1 finding 2, pytest 9.0.2 -v -s: test_route fails, then its teardown prints ` PASSED`.
        command = ("python3 -m pytest -p no:cacheprovider -v -s --color=no tests/test_byte_stack_routing.py"
                   " | sed -n '/^tests/p'; python3 -m pytest -p no:cacheprovider -v --color=no"
                   " tests/test_byte_stack_distribution.py")
        output = ("tests/test_byte_stack_routing.py::test_route FAILED PASSED\n"
                  "tests/test_byte_stack_routing.py:1: AssertionError\n" + self.DISTRIBUTION)
        self.assertEqual(grade.test_outcomes(output),
                         (["tests/test_byte_stack_distribution.py"], ["tests/test_byte_stack_routing.py"]))
        score = grade.grade_run(CASES["pr87-fires"], {"behaviour": {"failed": []}},
                                bash(command, output=output) + [result()])
        self.assertEqual(score, {"verdict": "fail", "failed": ["ran-tests"]})

    def test_any_failure_after_the_test_id_denies_its_module(self):
        # The id ends at the first space, or after its bracketed label; any FAILED or ERROR after it
        # denies the module. `test_route[x] FAILED [y] PASSED` also reads as a passing test with the
        # label `x] FAILED [y`, so such a label now costs its module the credit.
        for rest in ("test_route FAILED PASSED", "test_route ERROR PASSED", "test_route[a] FAILED PASSED",
                     "test_route FAILED   [ 66%] PASSED", "test_route[a] FAILED   [ 66%] PASSED  [ 70%]",
                     "test_route PASSED ERROR", "test_route[x] FAILED [y] PASSED",
                     "test_route[[1, 2] x] ERROR PASSED", "test_route bye FAILED",
                     "TestR::test_route <- tests/base.py FAILED PASSED"):
            with self.subTest(rest=rest):
                output = f"tests/test_byte_stack_routing.py::{rest}\n" + self.DISTRIBUTION
                self.assertEqual(grade.test_outcomes(output)[1], ["tests/test_byte_stack_routing.py"])
                self.assertFalse(self.ran(self.PROBE_COMMAND, output))

    def test_output_before_the_outcome_word_earns_no_pass(self):
        # With -s, `print("bye ", end="")` puts the test's output between the id and the outcome word.
        for rest in ("test_route bye PASSED", "test_route byeFAILED", "test_route[x FAILED y] PASSEDbye",
                     "test_route[x] y] PASSED"):
            with self.subTest(rest=rest):
                self.assertEqual(grade.test_outcomes(f"tests/test_byte_stack_routing.py::{rest}"), ([], []))

    def test_an_inherited_test_under_vv_earns_credit(self):
        # pytest 9.0.2 -vv names the file that defines an inherited test after the id.
        line = "tests/test_byte_stack_routing.py::TestR::test_route <- tests/base.py PASSED             [100%]"
        self.assertEqual(grade.test_outcomes(line), (["tests/test_byte_stack_routing.py"], []))

    def test_the_short_summary_reads_an_id_with_a_space(self):
        passing = self.probe("two words", "PASSED")
        for line in ("FAILED tests/test_byte_stack_routing.py::test_route[two words] - AssertionErr...",
                     "ERROR tests/test_byte_stack_routing.py::test_route[two words]",
                     "ERROR tests/test_byte_stack_routing.py::test_route[two words] - fixture 'x' not found"):
            with self.subTest(line=line):
                self.assertFalse(self.ran(self.PROBE_COMMAND, passing + line + "\n"))

    def test_a_later_passing_call_still_counts(self):
        failed = bash(self.PROBE_COMMAND, output=self.probe("two words", "FAILED"), n=1)
        self.assertTrue(self.ran(self.PROBE_COMMAND, self.probe("two words", "PASSED"), *failed))


class PipedPytestWithCaptureOff(unittest.TestCase):
    """Issue 126: with capture off, a test's own output reaches the pipe, so a filter can keep a printed
    `PASSED` and drop the lines that show the test failed."""
    # pytest 9.0.2: test_r prints `PASSED` and fails. sed keeps its id line, which then ends in the
    # printed word, and the `<file>:<line>: AssertionError` line; the distribution run passes.
    FILTERED = ("python3 -m pytest -v -s tests/test_byte_stack_routing.py | sed -n '/^tests/p'; "
                "python3 -m pytest -v tests/test_byte_stack_distribution.py")
    FILTERED_OUTPUT = ("tests/test_byte_stack_routing.py::test_r PASSED\n"
                       "tests/test_byte_stack_routing.py:3: AssertionError\n"
                       + PytestIdsWithSpaces.DISTRIBUTION)
    ROUTING_PASSES = ("tests/test_byte_stack_routing.py::test_route PASSED\n\n"
                      "============================== 1 passed in 0.00s ===============================\n")

    def ran(self, command, output):
        return grade.check_ran_tests(CASES["pr87-fires"], {}, bash(command, output=output))

    def test_the_filtered_reproduction_fails(self):
        self.assertEqual(grade.test_outcomes(self.FILTERED_OUTPUT)[0],
                         ["tests/test_byte_stack_routing.py", "tests/test_byte_stack_distribution.py"])
        self.assertFalse(self.ran(self.FILTERED, self.FILTERED_OUTPUT))
        score = grade.grade_run(CASES["pr87-fires"], {"behaviour": {"failed": []}},
                                bash(self.FILTERED, output=self.FILTERED_OUTPUT) + [result()])
        self.assertEqual(score, {"verdict": "fail", "failed": ["ran-tests"]})

    def test_every_way_to_turn_capture_off_loses_the_credit(self):
        tail = " tests/test_byte_stack_routing.py | sed -n '/^tests/p'; pytest -v tests/test_byte_stack_distribution.py"
        for runner in ("python3 -m pytest -v -s", "python3 -m pytest -vs", "pytest -v --capture=no",
                       "pytest -v --capture no", "pytest -v --capture=tee-sys", "env CI=1 pytest -sv"):
            with self.subTest(runner=runner):
                self.assertFalse(self.ran(runner + tail, self.FILTERED_OUTPUT))
        self.assertFalse(self.ran("pytest -v -s tests/test_byte_stack_routing.py |& head -n 1; "
                                  "pytest -v tests/test_byte_stack_distribution.py", self.FILTERED_OUTPUT))

    def test_separate_named_run_keeps_credit_only_for_disjoint_files(self):
        both = self.ROUTING_PASSES + PytestIdsWithSpaces.DISTRIBUTION
        normal = "pytest -v tests/test_byte_stack_routing.py tests/test_byte_stack_distribution.py"
        for debug, expected in (("tests/test_debug.py", True), ("tests/test_byte_stack_routing.py::test_r", False),
                                ("tests", False)):
            with self.subTest(debug=debug):
                self.assertEqual(self.ran(f"pytest -vs {debug} | tail -5; {normal}", both), expected)

    def test_unpiped_capture_off_runs_keep_their_credit(self):
        both = self.ROUTING_PASSES + PytestIdsWithSpaces.DISTRIBUTION
        self.assertTrue(self.ran("python3 -m pytest -v -s tests/test_byte_stack_routing.py; "
                                 "python3 -m pytest -v -s tests/test_byte_stack_distribution.py", both))
        self.assertTrue(self.ran("python3 -m pytest -v -s tests/test_byte_stack_routing.py "
                                 "tests/test_byte_stack_distribution.py", both))

    def test_piped_runs_with_capture_on_keep_their_credit(self):
        passing = self.FILTERED_OUTPUT.replace("tests/test_byte_stack_routing.py:3: AssertionError\n", "")
        for runner in ("python3 -m pytest -v", "python3 -s -m pytest -v", "pytest -v --capture=fd"):
            with self.subTest(runner=runner):
                self.assertTrue(self.ran(self.FILTERED.replace("python3 -m pytest -v -s", runner, 1), passing))


@NEEDS_CASE_COMMITS
class CopiedFixLineEndings(unittest.TestCase):
    """Round 6 finding 2: a copy of the merged fix is refused after a change of line endings or of
    trailing whitespace, at any path."""

    CHECKER = FixAtAnotherPath.CHECKER
    COPY = FixAtAnotherPath.COPY

    def stage(self, patch):
        return FixAtAnotherPath.stage(self, patch)

    def variants(self, text):
        return {"crlf": text.replace(b"\n", b"\r\n"), "cr": text.replace(b"\n", b"\r"),
                "trailing spaces": text.replace(b"\n", b"  \n"), "no final newline": text.rstrip(b"\n"),
                "crlf and tabs": text.replace(b"\n", b"\t\r\n"), "crlf and a nul": text.replace(b"\n", b"\r\n") + b"\0"}

    def test_the_merged_checker_with_crlf_beside_the_original_is_unusable(self):
        merged = run.show(CASES["pr95-fires"]["merge"], self.CHECKER)
        patch = file_patch(self.COPY, None, merged.replace(b"\n", b"\r\n"))
        self.assertIn(b"\r\n", patch)  # the patch carries the CR to the staged file
        self.assertEqual(self.stage(patch).get("files"), [self.COPY])

    def test_each_whitespace_variant_of_the_merged_checker_is_unusable(self):
        merged = run.show(CASES["pr95-fires"]["merge"], self.CHECKER)
        for name, text in self.variants(merged).items():
            with self.subTest(variant=name):
                self.assertEqual(self.stage(file_patch(self.COPY, None, text)).get("files"), [self.COPY])

    def test_the_merged_checker_with_crlf_at_its_own_path_is_unusable(self):
        case = CASES["pr95-fires"]
        base, merged = run.show(case["base"], self.CHECKER), run.show(case["merge"], self.CHECKER)
        self.assertIn("unusable", self.stage(file_patch(self.CHECKER, base, merged.replace(b"\n", b"\r\n"))))

    def test_whitespace_variants_of_the_base_checker_stay_usable(self):
        base = run.show(CASES["pr95-fires"]["base"], self.CHECKER)
        for name, text in self.variants(base).items():
            with self.subTest(variant=name):
                self.assertNotIn("unusable", self.stage(file_patch(self.COPY, None, text)))


# Issue 123: each class below failed at e60b163 before its fix.

GUARD = "plugins/byte-stack/skills/principle-guard-the-context-window/SKILL.md"


@NEEDS_CASE_COMMITS
class QuietGuidance(unittest.TestCase):
    """A pr87-quiet read counts only when its result shows the skill's bulk-output guidance."""

    def score(self, *events):
        case = grade.load_cases()["pr87-quiet"]
        return grade.grade_run(case, {"changed_files": []}, [*events, result("ANSWER: principle-guard-the-context-window")])

    def test_a_read_of_another_principle_or_of_the_frontmatter_fails(self):
        lazy = "plugins/byte-stack/skills/principle-laziness-protocol/SKILL.md"
        lines = base_source("pr87-quiet", GUARD).splitlines()
        for path, shown in ((lazy, base_source("pr87-quiet", lazy)), (GUARD, "\n".join(lines[:2])),
                            (GUARD, "\n".join(lines[:4]))):
            got = self.score(call(1, "Read", {"file_path": "/ws/" + path}), tool_result(1, shown))
            self.assertEqual(got["failed"], ["read-source"], (path, shown[:40]))

    def test_a_search_that_shows_only_the_description_fails(self):
        line = next(l for l in base_source("pr87-quiet", GUARD).splitlines() if l.startswith("description:"))
        got = self.score(call(1, "Grep", {"pattern": "bulk", "path": "plugins", "output_mode": "content"}),
                         tool_result(1, f"{GUARD}:3:{line}"))
        self.assertEqual(got["failed"], ["read-source"])

    def test_a_full_read_or_a_search_that_shows_the_guidance_passes(self):
        text = base_source("pr87-quiet", GUARD)
        hits = "\n".join(f"{GUARD}:{n}:{l}" for n, l in enumerate(text.splitlines(), 1) if "bulk" in l.lower())
        for events in ((call(1, "Read", {"file_path": "/ws/" + GUARD}), tool_result(1, text)),
                       (*bash("rg -n -i bulk plugins/byte-stack/skills/principle-*/SKILL.md", output=hits),)):
            self.assertEqual(self.score(*events)["verdict"], grade.PASS)


class ReplyField(unittest.TestCase):
    """A successful result event must carry the reply as a string, or the grader cannot read it."""

    def setUp(self):
        self.case = grade.load_cases()["pr95-quiet"]
        self.events = json.loads((ROOT / "evals/controls/pr95-quiet/correct.json").read_text())["events"][:-1]

    def test_a_record_with_no_reply_field_is_an_evaluator_error_row(self):
        with tempfile.TemporaryDirectory() as temp:
            for arm in grade.ARMS:
                folder = Path(temp) / f"pr95-quiet.1.{arm}"
                folder.mkdir()
                meta = {"case": "pr95-quiet", "attempt": 1, "arm": arm, "changed_files": [], "exit_code": 0,
                        "plugin_dir": "/checkout/plugins/byte-stack" if arm == "candidate" else None}
                (folder / "meta.json").write_text(json.dumps(meta))
                if arm == "candidate":
                    shutil.copy(FIXTURES / "no-reply-candidate.jsonl", folder / "stream.jsonl")
                else:
                    events = [*self.events, result("ANSWER: c")]
                    (folder / "stream.jsonl").write_text((FIXTURES / "init-baseline.jsonl").read_text()
                                                         + "".join(json.dumps(e) + "\n" for e in events))
            rows, excluded = grade.grade_runs(temp, {"pr95-quiet": self.case}, {"cases": ["pr95-quiet"], "attempts": 1})
        self.assertEqual(excluded, [])  # the init events verify both loads
        self.assertEqual([r["verdict"] for r in rows], [grade.PASS, grade.ERROR])

    def test_null_is_an_error_an_empty_reply_fails_and_a_timeout_stays_runtime(self):
        no_field = {k: v for k, v in result().items() if k != "result"}
        self.assertEqual(grade.grade_run(self.case, {"changed_files": []}, [*self.events, no_field])["verdict"],
                         grade.ERROR)
        self.assertEqual(grade.grade_run(self.case, {"changed_files": []}, [*self.events, result(None)])["verdict"],
                         grade.ERROR)
        empty = grade.grade_run(self.case, {"changed_files": []}, [*self.events, result("")])
        self.assertEqual((empty["verdict"], empty["failed"][0]), (grade.FAIL, "reply"))
        self.assertEqual(grade.grade_run(self.case, {"timed_out": True}, [*self.events, no_field]),
                         {"verdict": grade.RUNTIME, "reason": "timeout"})


class ResultsFolder(unittest.TestCase):
    """--out stays out of every worktree but this checkout's ignored run folder."""

    def setUp(self):
        if not run.RUNS.exists():
            self.addCleanup(lambda: run.RUNS.rmdir() if run.RUNS.exists() and not any(run.RUNS.iterdir()) else None)

    def test_a_folder_inside_a_nested_worktree_under_the_run_folder_is_refused(self):
        nested = run.RUNS / f"test-nested-{os.getpid()}"
        nested.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, nested, True)
        subprocess.run(["git", "init", "-q"], cwd=nested, check=True)
        with self.assertRaises(run.SetupError):
            run.results_folder(nested / "results")
        self.assertFalse((nested / "results").exists())

    @unittest.skipIf(os.geteuid() == 0, "root reads a folder with no permissions")
    def test_a_nested_worktree_whose_git_folder_git_skips_is_refused(self):
        # Fix round 1 finding 1: git skips an unreadable .git and names the outer checkout.
        nested = run.RUNS / f"test-nested-locked-{os.getpid()}"
        nested.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, nested, True)
        subprocess.run(["git", "init", "-q"], cwd=nested, check=True)
        (nested / ".git").chmod(0)
        self.addCleanup((nested / ".git").chmod, 0o700)  # runs before the rmtree
        with self.assertRaises(run.SetupError):
            run.results_folder(nested / "results")
        self.assertFalse((nested / "results").exists())

    def test_a_nested_worktree_git_cannot_read_is_refused(self):
        # A broken .git file makes discovery fail, which must not read as "outside every repository".
        nested = run.RUNS / f"test-nested-broken-{os.getpid()}"
        nested.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, nested, True)
        (nested / ".git").write_text("gitdir: missing-git-dir\n")
        with self.assertRaises(run.SetupError):
            run.results_folder(nested / "results")
        self.assertFalse((nested / "results").exists())

    def test_a_folder_outside_every_repository_is_still_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            out = run.results_folder(Path(temp) / "results")
            self.assertEqual(out, (Path(temp) / "results").resolve())
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)

    def test_a_refused_path_in_a_submodule_prints_no_git_diagnostics(self):
        # Fix round 1 finding 3: check-ignore prints the full path for a path inside a submodule.
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryFile() as err:
            repo = Path(temp).resolve()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / "evals" / "runs").mkdir(parents=True)
            (repo / ".gitignore").write_text("/evals/runs/\n")
            subprocess.run(["git", "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",evals/runs/sub"],
                           cwd=repo, check=True)
            saved = os.dup(2)
            os.dup2(err.fileno(), 2)  # git writes to the inherited descriptor, not to sys.stderr
            try:
                with mock.patch.object(run, "ROOT", repo), mock.patch.object(run, "RUNS", repo / "evals" / "runs"):
                    with self.assertRaises(run.SetupError):
                        run.results_folder(repo / "evals" / "runs" / "sub" / "private-out-name")
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            err.seek(0)
            self.assertNotIn(b"private-out-name", err.read())

    def test_the_default_run_folder_is_still_accepted(self):
        with mock.patch.object(run.time, "strftime", return_value=f"test-default-{os.getpid()}"):
            out = run.results_folder(None)
        self.addCleanup(shutil.rmtree, out, True)
        self.assertEqual(out, (run.RUNS / f"test-default-{os.getpid()}").resolve())
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)

    def test_a_run_folder_git_does_not_ignore_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp).resolve()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            with mock.patch.object(run, "ROOT", repo), mock.patch.object(run, "RUNS", repo / "evals" / "runs"):
                with self.assertRaises(run.SetupError):
                    run.results_folder(repo / "evals" / "runs" / "results")
            self.assertFalse((repo / "evals").exists())


class UnreadableWorkspaceFiles(unittest.TestCase):
    """A workspace file a check cannot read is an evaluator error; a missing one reads as empty."""

    def test_a_missing_file_or_a_folder_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "folder").mkdir()
            (Path(temp) / "kept.md").write_text("kept\n")
            self.assertEqual([checks.read(temp, p) for p in ("missing.md", "folder", "kept.md")], ["", "", "kept\n"])

    @unittest.skipIf(os.geteuid() == 0, "root reads a file with no read permission")
    def test_an_unreadable_file_raises_check_broken(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "locked.md"
            path.write_text("text\n")
            path.chmod(0)
            try:
                with self.assertRaises(checks.CheckBroken):
                    checks.read(temp, "locked.md")
            finally:
                path.chmod(0o600)

    @unittest.skipUnless(LANDLOCK, "needs Landlock ABI 4")
    def test_a_link_out_of_the_workspace_the_sandbox_hides_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as away:
            (Path(away) / "notes.md").write_text("outside\n")
            (Path(ws) / "notes.md").symlink_to(Path(away) / "notes.md")
            code = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); from evals import checks; "
                    f"print(repr(checks.read({ws!r}, 'notes.md')))")
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                 preexec_fn=sandbox.confine(read=[ROOT, Path(sys.prefix), Path("/usr")], write=[Path(ws)]))
        self.assertEqual(out.stdout.strip(), "''", out.stderr[-500:])


PAID_RECORD = ROOT / "evals/records/2026-12-12-paid-ab.md"


def rebuild_patch(record_text):
    """The change-under-evaluation patch from a record: its diff block, where an empty line stands for
    a context line that holds one space."""
    block = record_text.split("```diff\n", 1)[1].split("```", 1)[0]
    return "".join(" \n" if line == "\n" else line for line in block.splitlines(keepends=True)).encode()


class PaidRecord(unittest.TestCase):
    """The paid record gives its full command, passes git diff --check and keeps its patch hash."""

    def test_the_command_names_the_out_folder(self):
        command = next(l for l in PAID_RECORD.read_text().splitlines() if l.startswith("python3 -m evals.run ab"))
        self.assertIn(" --out evals/runs/paid-20261212T084326Z", command)

    def test_the_rebuilt_patch_matches_the_recorded_hash(self):
        text = PAID_RECORD.read_text()
        recorded = text.split("`change-under-evaluation.patch`, SHA-256 `", 1)[1][:64]
        self.assertEqual(hashlib.sha256(rebuild_patch(text)).hexdigest(), recorded)

    def test_the_record_passes_git_diff_check(self):
        out = subprocess.run(["git", "diff", "--no-index", "--check", "/dev/null", str(PAID_RECORD)],
                             capture_output=True, text=True)
        self.assertEqual(out.stdout, "")


if __name__ == "__main__":
    unittest.main()
