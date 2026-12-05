"""Run from any directory with python3 tests/test_byte_stack_run_dir_usage.py.

Covers bmode's scripts/run_dir_usage.py: a run dir over --max-gb exits 1 and is named with its heaviest build dirs, a root
under the limit exits 0, symlinks are not followed (a symlinked root exits 2), a hard-linked file counts once in each run dir
and build dir that holds it, bad input exits 2 with fixed text that leaves out the input, an unreadable directory or file
exits 2 instead of passing, --json carries the same result, and the script deletes nothing.
"""
import json
import os
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "plugins/byte-stack/skills/bmode/scripts/run_dir_usage.py"
KIB = 1024
LIMIT_GB = str(64 * KIB / 1024 ** 3)  # 64 KiB, so small fixtures cross it


def write(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def tree(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


class RunDirUsageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.runs = self.tmp / "runs"
        self.runs.mkdir()

    def run_script(self, *args, root=None):
        argv = [sys.executable, str(SCRIPT), str(root or self.runs), *args]
        return subprocess.run(argv, capture_output=True, text=True, timeout=60)

    def incident(self):
        """Four review rounds that each put a build dir in the run folder, beside a small report."""
        for n in range(1, 5):
            write(self.runs / "task-a" / f"r{n}" / "target" / "debug" / "app", (40 + n) * KIB)
            write(self.runs / "task-a" / f"r{n}" / "report.md", KIB)
        write(self.runs / "task-b" / "report.md", 2 * KIB)

    def test_over_limit_exits_1_and_names_the_run_dir_and_its_build_dirs(self):
        self.incident()
        result = self.run_script("--max-gb", LIMIT_GB)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("over the limit: task-a", result.stdout)
        self.assertNotIn("over the limit: task-a, task-b", result.stdout)
        for n in range(1, 5):
            self.assertIn(f"task-a/r{n}/target", result.stdout)
        heaviest = [line for line in result.stdout.splitlines() if "/target" in line]
        self.assertTrue(heaviest[0].endswith("task-a/r4/target"), heaviest)

    def test_under_limit_exits_0(self):
        self.incident()
        result = self.run_script("--max-gb", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("over the limit", result.stdout)
        self.assertIn("task-a/r1/target", result.stdout)

    def test_root_with_only_loose_files_exits_0(self):
        write(self.runs / "prep.sh", 2 * KIB)
        result = self.run_script("--max-gb", LIMIT_GB)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("0 run dirs", result.stdout)

    def test_symlinks_are_not_followed(self):
        outside = self.tmp / "outside"
        write(outside / "huge.bin", 200 * KIB)
        write(self.runs / "task-a" / "report.md", KIB)
        (self.runs / "task-a" / "link.bin").symlink_to(outside / "huge.bin")
        (self.runs / "task-a" / "target").symlink_to(outside, target_is_directory=True)
        (self.runs / "task-c").symlink_to(outside, target_is_directory=True)
        result = self.run_script("--max-gb", LIMIT_GB, "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual([r["name"] for r in data["run_dirs"]], ["task-a"])
        self.assertEqual(data["run_dirs"][0]["bytes"], KIB)
        self.assertEqual(data["build_dirs"], [])

    def test_hard_linked_file_counts_once(self):
        write(self.runs / "task-a" / "target" / "deps" / "app-1234", 40 * KIB)
        os.link(self.runs / "task-a" / "target" / "deps" / "app-1234", self.runs / "task-a" / "target" / "app")
        result = self.run_script("--max-gb", LIMIT_GB, "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["total_bytes"], 40 * KIB)
        self.assertEqual(data["run_dirs"][0]["bytes"], 40 * KIB)
        self.assertEqual(data["build_dirs"], [{"path": "task-a/target", "bytes": 40 * KIB}])

    def test_link_shared_with_the_root_still_counts_in_the_run_dir(self):
        app = self.runs / "task-a" / "r1" / "target" / "app"
        write(app, 100 * KIB)
        os.link(app, self.runs / "00-loose-link")  # scanned before task-a
        result = self.run_script("--max-gb", LIMIT_GB, "--json")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["over"], ["task-a"])
        self.assertEqual(data["run_dirs"], [{"name": "task-a", "bytes": 100 * KIB, "over": True}])
        self.assertEqual(data["build_dirs"], [{"path": "task-a/r1/target", "bytes": 100 * KIB}])
        self.assertEqual(data["total_bytes"], 100 * KIB)

    def test_link_shared_between_two_run_dirs_counts_in_each(self):
        app = self.runs / "task-a" / "target" / "app"
        write(app, 100 * KIB)
        write(self.runs / "task-b" / "target" / "placeholder", 0)
        os.link(app, self.runs / "task-b" / "target" / "app")
        result = self.run_script("--max-gb", LIMIT_GB, "--json")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["over"], ["task-a", "task-b"])
        self.assertEqual([r["bytes"] for r in data["run_dirs"]], [100 * KIB, 100 * KIB])
        self.assertEqual(data["build_dirs"], [{"path": "task-a/target", "bytes": 100 * KIB},
                                              {"path": "task-b/target", "bytes": 100 * KIB}])
        self.assertEqual(data["total_bytes"], 100 * KIB)

    def test_json_reports_the_same_result(self):
        self.incident()
        result = self.run_script("--max-gb", LIMIT_GB, "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["over"], ["task-a"])
        self.assertEqual(data["max_bytes"], 64 * KIB)
        self.assertEqual(data["run_dirs"][0], {"name": "task-a", "bytes": (41 + 42 + 43 + 44 + 4) * KIB, "over": True})
        self.assertEqual([b["path"] for b in data["build_dirs"]],
                         ["task-a/r4/target", "task-a/r3/target", "task-a/r2/target", "task-a/r1/target"])
        self.assertEqual(data["total_bytes"], (41 + 42 + 43 + 44 + 4 + 2) * KIB)

    def assert_fixed_error(self, result, expected, marker=None):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, f"run_dir_usage: {expected}\n")
        if marker:
            self.assertNotIn(marker, result.stderr)

    def test_missing_root_exits_2_with_fixed_text(self):
        marker = "synthetic-private-argument"
        result = self.run_script(root=self.tmp / marker)
        self.assert_fixed_error(result, "the runs root is not a directory", marker)

    def test_symlinked_root_exits_2_without_an_inventory(self):
        self.incident()
        alias = self.tmp / "alias"
        alias.symlink_to(self.runs, target_is_directory=True)
        for root in (alias, f"{alias}/"):
            result = self.run_script("--max-gb", LIMIT_GB, root=root)
            self.assert_fixed_error(result, "the runs root is a symlink; pass the directory it points to", "alias")
            self.assertNotIn("task-a", result.stderr)

    def test_bad_limit_exits_2(self):
        for limit in ("0", "-1", "inf", "nan", "1e400"):
            result = self.run_script("--max-gb", limit)
            self.assert_fixed_error(result, "--max-gb must be a finite number greater than 0")

    def test_bad_arguments_exit_2_with_fixed_text(self):
        marker = "synthetic-private-argument"
        self.assert_fixed_error(self.run_script("--max-gb", marker),
                                "--max-gb must be a finite number greater than 0", marker)
        self.assert_fixed_error(self.run_script("--top", marker), "--top must be a whole number, 0 or more", marker)
        for extra in (marker, f"--{marker}"):
            self.assert_fixed_error(self.run_script(extra),
                                    "unknown or missing arguments; run with --help for usage", marker)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads any directory")
    def test_unreadable_directory_or_file_exits_2(self):
        target = self.runs / "task-a" / "r1" / "target"
        write(target / "app", 100 * KIB)
        expected = "could not read every directory and file under the runs root; the measurement is incomplete"
        # 0: the directory cannot be listed; read without search: listed, but its files cannot be stat'ed.
        for mode in (0, stat.S_IRUSR):
            target.chmod(mode)
            try:
                result = self.run_script("--max-gb", "1", "--json")
            finally:
                target.chmod(0o700)
            self.assert_fixed_error(result, expected, "task-a")

    def test_never_deletes(self):
        self.incident()
        before = tree(self.runs)
        self.run_script("--max-gb", LIMIT_GB)
        self.run_script("--max-gb", LIMIT_GB, "--json")
        self.assertEqual(tree(self.runs), before)


if __name__ == "__main__":
    unittest.main()
