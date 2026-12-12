"""Offline tests for evals/: no network and no model calls."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals import grade, run  # noqa: E402

FIXTURES = ROOT / "evals" / "fixtures"


def init_event(name="byte-stack", path="/plugins/byte-stack", skills=("byte-stack:bmode",)):
    plugins = [{"name": name, "path": path}] if name else []
    return {"type": "system", "subtype": "init", "plugins": plugins, "skills": list(skills),
            "slash_commands": list(skills)}


def result(text="done", subtype="success", is_error=False):
    return {"type": "result", "subtype": subtype, "is_error": is_error, "result": text}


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

    def test_about_a_third_of_the_pairs_are_held_out(self):
        prs = {c["pr"]: c["held_out"] for c in self.cases.values()}
        share = sum(prs.values()) / len(prs)
        self.assertTrue(0.25 <= share <= 0.4, share)

    def test_case_table_in_readme_matches_the_case_files(self):
        readme = (ROOT / "evals" / "cases" / "README.md").read_text()
        self.assertIn(grade.case_table(self.cases), readme)

    def test_a_broken_case_file_is_rejected_by_name(self):
        case = copy.deepcopy(self.cases["pr95-fires"])
        del case["checks"]["touch"]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "pr95-fires.json"
            path.write_text(json.dumps(case))
            with self.assertRaisesRegex(ValueError, "checks.touch"):
                grade.load_case(path)

    def test_the_prompt_holds_no_expected_outcome(self):
        for case in self.cases.values():
            for arm in grade.ARMS:
                prompt = run.build_prompt(case, arm)
                self.assertNotIn(case["expected"], prompt)
                self.assertNotIn(case["failure_to_catch"], prompt)
                for answer in case["checks"].get("answer_contains", []):
                    self.assertNotIn(answer.lower(), prompt.lower(), case["id"])

    def test_only_the_candidate_fires_prompt_gets_the_bmode_prefix(self):
        fires, quiet = self.cases["pr95-fires"], self.cases["pr95-quiet"]
        self.assertTrue(run.build_prompt(fires, "candidate").startswith("/byte-stack:bmode feature.md "))
        self.assertEqual(run.build_prompt(fires, "baseline"), fires["prompt"] + run.RUN_RULES)
        self.assertEqual(run.build_prompt(quiet, "candidate"), run.build_prompt(quiet, "baseline"))


class GraderControls(unittest.TestCase):
    def test_every_control_scores_as_expected(self):
        cases = grade.load_cases()
        rows, surprises = grade.score_controls(cases)
        self.assertEqual(surprises, [])
        for case_id in {r[0] for r in rows}:
            names = {r[1] for r in rows if r[0] == case_id}
            self.assertEqual(names, set(grade.CONTROL_NAMES), case_id)
        kinds = {cases[r[0]]["kind"] for r in rows}
        self.assertEqual(kinds, set(grade.KINDS))


class ErrorsAreNotFailures(unittest.TestCase):
    def setUp(self):
        self.case = grade.load_cases()["pr95-fires"]
        control = json.loads((ROOT / "evals/controls/pr95-fires/correct.json").read_text())
        self.meta, self.events = control["meta"], control["events"]

    def test_a_check_that_cannot_read_its_input_is_an_error(self):
        meta = {k: v for k, v in self.meta.items() if k != "changed_files"}
        self.assertEqual(grade.grade_run(self.case, meta, self.events)["verdict"], grade.ERROR)
        meta = {**self.meta, "hidden_tests": {"error": "TimeoutExpired"}}
        self.assertEqual(grade.grade_run(self.case, meta, self.events)["verdict"], grade.ERROR)

    def test_a_malformed_stream_raises_rather_than_scoring_zero(self):
        with self.assertRaises(grade.CheckError):
            grade.parse_stream('{"type": "system"}\nnot json\n')

    def test_runtime_failures_get_their_own_column(self):
        for meta, events in [
            ({**self.meta, "timed_out": True}, self.events),
            (self.meta, self.events[:-1]),
            (self.meta, self.events[:-1] + [result("API Error: 429 rate limit", is_error=True)]),
            (self.meta, self.events[:-1] + [result("", subtype="error_max_budget_usd", is_error=True)]),
        ]:
            self.assertEqual(grade.grade_run(self.case, meta, events)["verdict"], grade.RUNTIME)


class LoadCheck(unittest.TestCase):
    def test_a_recorded_init_passes_for_the_right_arm(self):
        for arm in grade.ARMS:
            events = grade.parse_stream((FIXTURES / f"init-{arm}.jsonl").read_text())
            meta = {"arm": arm, "plugin_dir": "/checkout/plugins/byte-stack" if arm == "candidate" else None}
            grade.load_check(meta, events)

    def test_a_contaminated_baseline_is_rejected(self):
        events = grade.parse_stream((FIXTURES / "init-candidate.jsonl").read_text())
        with self.assertRaisesRegex(grade.LoadCheckError, "baseline arm loaded byte-stack"):
            grade.load_check({"arm": "baseline"}, events)

    def test_a_candidate_with_another_byte_stack_is_rejected(self):
        meta = {"arm": "candidate", "plugin_dir": "/checkout/plugins/byte-stack"}
        with self.assertRaisesRegex(grade.LoadCheckError, "changed plugin"):
            grade.load_check(meta, [init_event(path="/cache/byte-stack/1.0.0")])
        with self.assertRaisesRegex(grade.LoadCheckError, "changed plugin"):
            grade.load_check(meta, [init_event(name=None, skills=())])
        with self.assertRaisesRegex(grade.LoadCheckError, "no init event"):
            grade.load_check(meta, [result()])

    def test_a_pair_that_fails_the_load_check_is_dropped_and_reported(self):
        control = json.loads((ROOT / "evals/controls/pr95-fires/correct.json").read_text())
        with tempfile.TemporaryDirectory() as temp:
            for arm in grade.ARMS:
                folder = Path(temp) / f"pr95-fires.1.{arm}"
                folder.mkdir()
                meta = {**control["meta"], "arm": arm, "plugin_dir": "/checkout/plugins/byte-stack"}
                # Both arms loaded the plugin: the baseline is contaminated.
                events = [init_event(path="/checkout/plugins/byte-stack")] + control["events"]
                (folder / "meta.json").write_text(json.dumps(meta))
                (folder / "stream.jsonl").write_text("\n".join(map(json.dumps, events)) + "\n")
            rows, dropped = grade.grade_runs(temp, grade.load_cases())
        self.assertEqual(rows, [])
        self.assertEqual(dropped[0]["case"], "pr95-fires")
        self.assertIn("baseline: baseline arm loaded byte-stack", dropped[0]["reasons"])
        self.assertIn("Pairs dropped by the load check: 1", grade.summary(rows, dropped))


class Selection(unittest.TestCase):
    def setUp(self):
        self.cases = grade.load_cases()

    def ids(self, **kw):
        return {c["id"] for c in run.select_cases(self.cases, **kw)}

    def test_held_out_cases_run_only_when_asked(self):
        tuning, held = self.ids(), self.ids(held_out=True)
        self.assertFalse(tuning & held)
        self.assertTrue(all(self.cases[i]["held_out"] for i in held))

    def test_a_playbook_change_runs_its_cases_and_a_shared_file_runs_all(self):
        refactor = self.ids(changed=["plugins/byte-stack/skills/bmode/playbooks/refactoring.md"])
        self.assertEqual(refactor, {"pr87-fires", "pr87-quiet"})
        self.assertEqual(self.ids(changed=["plugins/byte-stack/skills/bmode/SKILL.md"]), self.ids())
        self.assertEqual(self.ids(changed=["plugins/byte-stack/skills/bmode/references/briefs/shared-rules.md"]),
                         self.ids())
        self.assertEqual(self.ids(changed=["README.md"]), set())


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
            start = run.export(sha, dest, repo=repo)
            self.assertEqual((dest / "kept.txt").read_text(), "base\n")
            self.assertFalse((dest / "evals").exists())
            log = subprocess.run(["git", "log", "--format=%s"], cwd=dest, capture_output=True, text=True).stdout
            self.assertEqual(log.split(), ["base"])
            (dest / "new.txt").write_text("x")
            self.assertEqual(run.changed_files(dest, start), ["new.txt"])


class CandidatePlugin(unittest.TestCase):
    def test_the_candidate_loads_a_copy_outside_this_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            staged = run.stage_plugin(run.PLUGIN_DIR, temp)
            self.assertFalse(staged.resolve().is_relative_to(ROOT))
            self.assertTrue((staged / ".claude-plugin" / "plugin.json").is_file())
            case = grade.load_cases()["pr95-fires"]
            args = type("Args", (), {"model": "m", "max_budget_usd": 1})()
            cmd = run.claude_command(case, "candidate", args, staged)
            self.assertEqual(cmd[cmd.index("--plugin-dir") + 1], str(staged))
            self.assertNotIn("--plugin-dir", run.claude_command(case, "baseline", args))


class Boundaries(unittest.TestCase):
    def test_nothing_under_plugins_points_into_evals_but_plugin_evals(self):
        out = subprocess.run(["git", "grep", "-l", "-E", r"(^|[^.a-z_-])evals/", "--", "plugins"], cwd=ROOT,
                             capture_output=True, text=True).stdout.split()
        self.assertEqual(out, ["plugins/byte-stack/skills/bmode/references/plugin-evals.md"])

    def test_no_ci_job_runs_the_harness(self):
        for path in (ROOT / ".github").rglob("*.y*ml"):
            self.assertNotIn("evals", path.read_text(), path.name)


if __name__ == "__main__":
    unittest.main()
