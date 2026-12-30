"""Unit and synthetic integration tests for the byte-stack performance scan (tests/perf/)."""
from __future__ import annotations

import copy
import getpass
import io
import json
import math
import os
from pathlib import Path
import random
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

# Git sets these for its own hooks, where they would point the Git calls below at another repository.
for _name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
    os.environ.pop(_name, None)

try:
    import jsonschema  # type: ignore
except ImportError:  # pragma: no cover
    jsonschema = None

ROOT = Path(__file__).resolve().parents[1]
PERF_DIR = ROOT / "tests" / "perf"
PLUGIN_SRC = ROOT / "plugins" / "byte-stack"

if str(PERF_DIR) not in sys.path:
    sys.path.insert(0, str(PERF_DIR))

import baseline as base_mod
import fingerprint as fp_mod
import fixtures as fix_mod
import sampler as samp_mod
import scoring as score_mod
import scan as scan_mod


def _make_valid_baseline(
    *,
    commit: str = "a" * 40,
    fp_hash: str = "b" * 64,
    cfg_sha: str = "c" * 64,
    calib_sha: str = "d" * 64,
    score_val: float = 75.0,
) -> dict:
    return base_mod.build_baseline_record(
        commit=commit,
        fingerprint=fp_hash,
        config_sha256=cfg_sha,
        calibration_sha256=calib_sha,
        scores={g: {m: score_val for m in score_mod.METRICS} for g in score_mod.GROUPS},
    )


def _uniform_samples(value: float, n: int = 200) -> list[float]:
    return [float(value) for _ in range(n)]


class RuLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="ru-test-")
        cls.ru_bin = Path(cls._tmp.name) / "ru"
        res = subprocess.run(
            ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", "-o", str(cls.ru_bin), str(PERF_DIR / "ru.c")],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, f"gcc failed: {res.stderr}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _run_ru(self, argv: list[str]) -> tuple[int, list[dict[str, int]]]:
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "ru.log"
            with samp_mod.bind_fd3(log):
                proc = subprocess.run([str(self.ru_bin), *argv], capture_output=True, pass_fds=(3,), timeout=30)
            rows = samp_mod.parse_ru_lines(log.read_text(encoding="utf-8"))
            return proc.returncode, rows

    def test_ru_missing_args_exits_2(self) -> None:
        proc = subprocess.run([str(self.ru_bin)], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("usage: ru", proc.stderr)

    def test_ru_cpu_time_excludes_sleep(self) -> None:
        # U (utime + stime) must not count time the child spends asleep.
        rc, rows = self._run_ru([sys.executable, "-c", "import time; time.sleep(0.3)"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(rows), 1)
        self.assertLess(rows[0]["utime_us"] + rows[0]["stime_us"], 150_000)

    def test_ru_true_low_rss_and_exit_codes(self) -> None:
        rc_true, rows_true = self._run_ru(["/bin/true"])
        self.assertEqual(rc_true, 0)
        self.assertEqual(len(rows_true), 1)
        row = rows_true[0]
        self.assertEqual(row["exit"], 0)
        self.assertGreater(row["maxrss_kb"], 0)
        # Must stay well below Python's ~15.7 MB parent RSS inflation.
        self.assertLess(row["maxrss_kb"], 8000)

        rc_false, rows_false = self._run_ru(["/bin/false"])
        self.assertEqual(rc_false, 1)
        self.assertEqual(rows_false[0]["exit"], 1)

        rc_42, rows_42 = self._run_ru([sys.executable, "-c", "import sys; sys.exit(42)"])
        self.assertEqual(rc_42, 42)
        self.assertEqual(rows_42[0]["exit"], 42)

    def test_ru_records_io_and_rss_growth(self) -> None:
        rc_base, rows_base = self._run_ru([sys.executable, "-c", "pass"])
        self.assertEqual(rc_base, 0)
        self.assertEqual(len(rows_base), 1)
        base_rss = rows_base[0]["maxrss_kb"]

        rc, rows = self._run_ru(
            [
                sys.executable,
                "-c",
                (
                    "import os; "
                    "buf = bytearray(32 * 1024 * 1024); "
                    "buf[::4096] = b'\\x01' * (len(buf) // 4096); "
                    "fd = os.open('/dev/null', os.O_WRONLY); "
                    "os.write(fd, b'x' * 524288); "
                    "os.close(fd)"
                ),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(rows), 1)
        self.assertGreaterEqual(rows[0]["wchar"], 524288)
        self.assertGreater(rows[0]["rchar"], 0)
        self.assertGreater(rows[0]["syscr"], 0)
        self.assertGreaterEqual(rows[0]["maxrss_kb"], base_rss + 16384)

    def test_ru_signal_exit_and_exec_failure(self) -> None:
        rc_sig, rows_sig = self._run_ru(
            [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"]
        )
        self.assertEqual(rc_sig, 143)
        self.assertEqual(len(rows_sig), 1)
        self.assertEqual(rows_sig[0]["exit"], 143)

        rc_exec, rows_exec = self._run_ru(["/nonexistent/ru-missing-exec-target"])
        self.assertEqual(rc_exec, 127)
        self.assertEqual(len(rows_exec), 1)
        self.assertEqual(rows_exec[0]["exit"], 127)


class FingerprintTests(unittest.TestCase):
    def test_deterministic_and_sensitive_to_every_fact(self) -> None:
        base_facts = fp_mod.collect_facts(
            cpu_model="Test CPU",
            core_count=8,
            governor="performance",
            kernel_major="7",
            python_version="3.14.0",
            hyperfine_version="1.19.0",
            rustc_version="1.89.0",
            cargo_version="1.89.0",
        )
        h0 = fp_mod.compute_fingerprint(base_facts)
        self.assertEqual(len(h0), 64)
        self.assertEqual(h0, fp_mod.compute_fingerprint(dict(base_facts)))

        mutations = {
            "cpu_model": "Other CPU",
            "core_count": 16,
            "governor": "powersave",
            "kernel_major": "6",
            "python_version": "3.13.0",
            "hyperfine_version": "1.18.0",
            "rustc_version": "1.90.0",
            "cargo_version": "1.90.0",
        }
        self.assertEqual(set(mutations), set(base_facts))
        for key, new_val in mutations.items():
            altered = dict(base_facts)
            altered[key] = new_val
            self.assertNotEqual(h0, fp_mod.compute_fingerprint(altered), f"hash unchanged when {key} changed")

    def test_excludes_hostname_and_username(self) -> None:
        h, facts = fp_mod.host_fingerprint(hyperfine_version="1.19.0")
        self.assertEqual(
            set(facts.keys()),
            {
                "cpu_model",
                "core_count",
                "governor",
                "kernel_major",
                "python_version",
                "hyperfine_version",
                "rustc_version",
                "cargo_version",
            },
        )
        serialized = json.dumps({"fingerprint": h, "facts": facts})
        self.assertNotIn(socket.gethostname(), serialized)
        self.assertNotIn(os.uname().nodename, serialized)
        user = getpass.getuser()
        if len(user) >= 3:
            self.assertNotIn(user, serialized)

    def test_missing_hyperfine_raises(self) -> None:
        with self.assertRaises(fp_mod.FingerprintError):
            fp_mod.read_hyperfine_version("/nonexistent/hyperfine-missing-binary")

    def test_hyperfine_version_timeout_raises_fingerprint_error(self) -> None:
        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(["hyperfine", "--version"], 10),
        ):
            with self.assertRaises(fp_mod.FingerprintError):
                fp_mod.read_hyperfine_version("hyperfine")


class FixturesTests(unittest.TestCase):
    def test_fixtures_are_reproducible_and_match_expected_digest(self) -> None:
        expected = json.loads((PERF_DIR / "expected.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="fix-a-") as d1, tempfile.TemporaryDirectory(prefix="fix-b-") as d2:
            r1, r2 = Path(d1), Path(d2)
            info1 = fix_mod.build_fixtures(r1, PLUGIN_SRC)
            info2 = fix_mod.build_fixtures(r2, PLUGIN_SRC)

            dig1 = fix_mod.fixture_content_digest(r1)
            dig2 = fix_mod.fixture_content_digest(r2)
            self.assertEqual(dig1, dig2)
            self.assertEqual(dig1, expected["fixture_digest"])

            # Verify transcript sizes and compaction boundary placement.
            tdir = r1 / "transcripts"
            self.assertGreaterEqual((tdir / "transcript_64kb.jsonl").stat().st_size, 64 * 1024 - 512)
            self.assertGreaterEqual((tdir / "transcript_1mb.jsonl").stat().st_size, 1024 * 1024 - 512)
            self.assertGreaterEqual((tdir / "transcript_4mb.jsonl").stat().st_size, 4 * 1024 * 1024 - 512)
            t8_path = tdir / "transcript_8mb_boundary.jsonl"
            self.assertGreaterEqual(t8_path.stat().st_size, 8 * 1024 * 1024 - 512)

            self.assertNotIn("compact_boundary", (tdir / "transcript_64kb.jsonl").read_text(encoding="utf-8"))
            with t8_path.open("rb") as fh:
                fh.seek(-256 * 1024, os.SEEK_END)
                tail = fh.read().decode("utf-8", "replace")
            self.assertIn("compact_boundary", tail)

            # Verify 300-file repo has exactly 300 tracked files.
            ls = subprocess.run(
                ["git", "-C", info1["repo300"], "ls-files"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(len(ls.stdout.splitlines()), 300)

            # Verify reset helper restores init_fresh cleanly.
            self.assertTrue((Path(info2["init_repo"]) / "README.md").is_file())
            (Path(info2["init_repo"]) / ".byte-stack").mkdir()
            fix_mod.reset_case("init_fresh", r2)
            self.assertFalse((Path(info2["init_repo"]) / ".byte-stack").exists())

    def test_normalize_stdout_strips_dynamic_tokens(self) -> None:
        raw = (
            "root=/tmp/fix-123/project plugin=/opt/byte-stack "
            "handoff-20261211-025501-abc12345.md (12:34:56) 2026-12-11T02:55:01Z\n"
            "home: /tmp/handoff-check-abcd1234\n"
        )
        norm = fix_mod.normalize_stdout(raw, fixture_root=Path("/tmp/fix-123"), plugin_src=Path("/opt/byte-stack"))
        self.assertIn("<FIXTURE_ROOT>/project", norm)
        self.assertIn("<PLUGIN_ROOT>", norm)
        self.assertIn("handoff-<TS>-abc12345.md", norm)
        self.assertIn("(<HH:MM:SS>)", norm)
        self.assertIn("<ISO_TS>", norm)
        self.assertIn("home: <TEMP_HANDOFF_CHECK>", norm)

    def test_build_refuses_non_empty_directory_and_leaves_it_untouched(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fix-nonempty-") as d:
            dest = Path(d)
            sentinel = dest / "sentinel.txt"
            sentinel.write_text("keep me\n", encoding="utf-8")

            with self.assertRaises(fix_mod.FixtureError) as ctx:
                fix_mod.build_fixtures(dest, PLUGIN_SRC)
            self.assertNotIn(str(dest), str(ctx.exception))
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me\n")

            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc = fix_mod.main(["build", str(dest), str(PLUGIN_SRC)])
            self.assertEqual(rc, 2)
            self.assertNotIn(str(dest), err.getvalue())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me\n")

    def test_reset_unknown_case_prints_fixed_text_without_echoing_input(self) -> None:
        hostile = "SECRET_RESET_CASE_999"
        with tempfile.TemporaryDirectory(prefix="fix-reset-") as d:
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc = fix_mod.main(["reset", hostile, d])
            self.assertEqual(rc, 2)
            self.assertIn("unknown reset case", err.getvalue())
            self.assertNotIn(hostile, err.getvalue())
            self.assertNotIn(d, err.getvalue())

    def test_generate_expected_ignores_untracked_plugin_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fix-plugin-") as d:
            repo = Path(d)
            plugin = repo / PLUGIN_SRC.relative_to(ROOT)
            tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "plugins/byte-stack"], cwd=ROOT)
            subprocess.run(
                ["git", "checkout-index", f"--prefix={repo}/", "-z", "--stdin"], cwd=ROOT, input=tracked, check=True
            )
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "add", "-f", "plugins"], cwd=repo, check=True)
            clean = fix_mod.generate_expected(plugin)

            briefs = plugin / "skills/bmode/references/briefs"
            (briefs / "check-final.out").write_text("local output\n", encoding="utf-8")
            cache = briefs / "__pycache__"
            cache.mkdir()
            (cache / "local.pyc").write_bytes(b"local bytecode")
            self.assertEqual(fix_mod.generate_expected(plugin), clean)

    def test_tracked_plugin_skips_deleted_files_and_directory_replacements(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fix-plugin-") as d:
            repo = Path(d)
            plugin = repo / "plugin"
            plugin.mkdir()
            for name in ("keep", "deleted", "replaced"):
                (plugin / name).touch()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "add", "-f", "plugin"], cwd=repo, check=True)
            (plugin / "deleted").unlink()
            (plugin / "replaced").unlink()
            (plugin / "replaced").mkdir()
            (plugin / "keep").write_text("edited", encoding="utf-8")

            copied = fix_mod.tracked_plugin(plugin, repo)
            self.assertEqual(list(copied.iterdir()), [copied / "keep"])
            self.assertEqual((copied / "keep").read_text(encoding="utf-8"), "edited")

    def test_tracked_plugin_uses_untracked_directory_in_place(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fix-plugin-") as d:
            repo = Path(d)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            plugin = repo / "plugin"
            plugin.mkdir()
            (plugin / "script.py").touch()

            self.assertEqual(fix_mod.tracked_plugin(plugin, repo), plugin)

    def test_tracked_plugin_rejects_missing_source(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fix-plugin-") as d:
            with self.assertRaisesRegex(fix_mod.FixtureError, "^missing plugin source directory$"):
                fix_mod.tracked_plugin(Path(d) / "missing", Path(d))

    def test_tracked_plugin_reports_missing_git(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fix-plugin-") as d, mock.patch.dict(os.environ, {"PATH": d}):
            with self.assertRaisesRegex(fix_mod.FixtureError, "^could not run Git$"):
                fix_mod.tracked_plugin(Path(d), Path(d))

    def test_tracked_plugin_copies_conflicted_symlink_once(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fix-plugin-") as d:
            repo = Path(d)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / "link").symlink_to("working")
            # A conflict lists the same path once per index stage.
            entries = []
            for stage, target in ((2, "ours"), (3, "theirs")):
                blob = subprocess.check_output(
                    ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=target, text=True
                ).strip()
                entries.append(f"120000 {blob} {stage}\tlink\n")
            subprocess.run(
                ["git", "update-index", "--index-info"], cwd=repo, input="".join(entries), text=True, check=True
            )

            copied = fix_mod.tracked_plugin(repo, repo)
            self.assertNotEqual(copied, repo)
            self.assertEqual(os.readlink(copied / "link"), "working")

    def test_tracked_plugin_ignores_unrelated_git_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fix-plugin-") as d:
            repo = Path(d)
            other = repo / "other"
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "init", "-q", str(other)], cwd=repo, check=True)
            (repo / "tracked").touch()
            (repo / "local").touch()
            subprocess.run(["git", "add", "-f", "tracked"], cwd=repo, check=True)

            with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
                copied = fix_mod.tracked_plugin(repo, repo)
            self.assertEqual(list(copied.iterdir()), [copied / "tracked"])

    def test_tracked_plugin_reports_git_errors_without_paths(self) -> None:
        for broken in ("index", "gitfile"):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory(prefix="fix-plugin-") as d:
                repo = Path(d)
                if broken == "index":
                    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                    (repo / ".git/index").write_bytes(b"broken")
                else:
                    (repo / ".git").write_text(f"gitdir: {repo}/missing\n", encoding="utf-8")

                with self.assertRaises(fix_mod.FixtureError) as ctx:
                    fix_mod.tracked_plugin(repo, repo)
                self.assertNotIn(d, str(ctx.exception))

                result = subprocess.run(
                    [sys.executable, str(PERF_DIR / "fixtures.py"), "expected", d, "--out", "-"],
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 2)
                self.assertNotIn(d, result.stderr)
                self.assertIn("fixtures expected error", result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_expected_command_generates_valid_expected_json(self) -> None:
        cfg = json.loads((PERF_DIR / "config.json").read_text(encoding="utf-8"))
        expected_disk = json.loads((PERF_DIR / "expected.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="fix-exp-") as d:
            out_path = Path(d) / "expected.json"
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with mock.patch("sys.stdout", out_buf), mock.patch("sys.stderr", err_buf):
                rc = fix_mod.main(["expected", str(PLUGIN_SRC), "--out", str(out_path)])
            self.assertEqual(rc, 0, err_buf.getvalue())
            self.assertNotIn(str(out_path), out_buf.getvalue())
            generated = json.loads(out_path.read_text(encoding="utf-8"))

        self.assertEqual(set(generated.keys()), {"schema_version", "fixture_digest", "benchmarks"})
        self.assertEqual(generated["schema_version"], 1)
        self.assertRegex(generated["fixture_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(set(generated["benchmarks"].keys()), {b["id"] for b in cfg["benchmarks"]})
        for bid, entry in generated["benchmarks"].items():
            self.assertEqual(set(entry.keys()), {"stdout_sha256"}, f"unexpected keys for {bid}")
            self.assertRegex(entry["stdout_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(generated, expected_disk)


class ScoringAndPolicyTests(unittest.TestCase):
    def test_weights_and_config_alignment(self) -> None:
        cfg = json.loads((PERF_DIR / "config.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(sum(score_mod.GROUP_WEIGHTS.values()), 1.0, places=9)
        self.assertAlmostEqual(sum(score_mod.METRIC_WEIGHTS.values()), 1.0, places=9)
        self.assertEqual(cfg["group_weights"], score_mod.GROUP_WEIGHTS)
        self.assertEqual(cfg["metric_weights"], score_mod.METRIC_WEIGHTS)
        self.assertEqual(len(score_mod.GROUPS) * len(score_mod.METRICS), 32)

    def test_order_stat_bounds_exact_spec_values(self) -> None:
        self.assertEqual(score_mod.order_stat_bounds(200, 0.95), (184, 197))
        self.assertEqual(score_mod.order_stat_bounds(100, 0.95), (90, 100))
        l_med, u_med = score_mod.order_stat_bounds(200, 0.50)
        self.assertLess(l_med, 100)
        self.assertGreater(u_med, 100)

    def test_sub_score_formula_and_clamping(self) -> None:
        g, k = 10.0, 160.0
        self.assertEqual(score_mod.sub_score(0.0, g, k), 100.0)
        self.assertEqual(score_mod.sub_score(5.0, g, k), 100.0)
        self.assertEqual(score_mod.sub_score(10.0, g, k), 100.0)
        self.assertEqual(score_mod.sub_score(160.0, g, k), 0.0)
        self.assertEqual(score_mod.sub_score(300.0, g, k), 0.0)
        # Geometric mean sqrt(g * k) = 40.0 maps to exactly 50.0.
        self.assertAlmostEqual(score_mod.sub_score(math.sqrt(g * k), g, k), 50.0, places=9)
        expected_20 = 100.0 * math.log(160.0 / 20.0) / math.log(160.0 / 10.0)
        self.assertAlmostEqual(score_mod.sub_score(20.0, g, k), expected_20, places=9)

    def test_category_worst_benchmark_and_error_gate(self) -> None:
        by_group = {g: [f"b_{g}_1", f"b_{g}_2"] for g in score_mod.GROUPS}
        anchors = {
            bid: {m: {"g": 10.0, "k": 160.0} for m in score_mod.METRICS}
            for bids in by_group.values()
            for bid in bids
        }
        samples = {
            bid: {
                "exit_ok": True,
                "digest_ok": True,
                "samples": {m: _uniform_samples(20.0, 200) for m in score_mod.METRICS},
            }
            for bids in by_group.values()
            for bid in bids
        }
        # Make b_INIT_2 slower on L -> worst benchmark in group determines INIT.L.
        samples["b_INIT_2"]["samples"]["L"] = _uniform_samples(80.0, 200)
        # Trip digest error gate on b_ASSETS_1 -> all ASSETS.* become 0.0.
        samples["b_ASSETS_1"]["digest_ok"] = False

        cats, _ = score_mod.score_categories(by_group, samples, anchors, [("INIT", "L"), ("ASSETS", "L"), ("ASSETS", "IO")])
        self.assertAlmostEqual(cats["INIT"]["L"]["point"], score_mod.sub_score(80.0, 10.0, 160.0), places=9)
        self.assertEqual(cats["INIT"]["L"]["worst_benchmark"], "b_INIT_2")
        self.assertEqual(cats["ASSETS"]["L"]["point"], 0.0)
        self.assertTrue(cats["ASSETS"]["L"]["error_gate"])
        self.assertEqual(cats["ASSETS"]["IO"]["point"], 0.0)
        self.assertTrue(cats["ASSETS"]["IO"]["error_gate"])

    def test_epsilon_and_calibration_pair_check(self) -> None:
        self.assertEqual(score_mod.compute_epsilon([70.0, 70.2, 70.1, 70.3, 70.0, 70.2, 70.1, 70.2]), 2.0)
        # Spread with IQR = 7.0 -> 6.0 * 7.0 = 42.0 > 2.0.
        spread = [60.0, 62.0, 64.0, 66.0, 68.0, 70.0, 72.0, 74.0]
        self.assertAlmostEqual(score_mod.compute_epsilon(spread), 42.0, places=9)

        def make_run(val: float) -> dict:
            return {
                g: {m: {"point": val, "opt": val + 0.5, "pes": val - 0.5, "error_gate": False} for m in score_mod.METRICS}
                for g in score_mod.GROUPS
            }

        eps = {g: {m: 2.0 for m in score_mod.METRICS} for g in score_mod.GROUPS}
        tight_runs = [make_run(75.0 + (i % 2) * 0.4) for i in range(8)]
        self.assertEqual(score_mod.calibration_pair_check(tight_runs, eps), [])

        # Inject one noisy run that drops 4 points -> pair check must fail!
        noisy_runs = list(tight_runs)
        noisy_runs[7] = make_run(70.0)
        failures = score_mod.calibration_pair_check(noisy_runs, eps)
        self.assertTrue(any(f["kind"] == "false_regression" for f in failures))

    def test_calibration_pair_check_normal_draws_at_new_vs_old_multiplier(self) -> None:
        cfg = json.loads((PERF_DIR / "config.json").read_text(encoding="utf-8"))
        cfg_multiplier = float(cfg["iqr_multiplier"])
        cfg_min_eps = float(cfg["min_epsilon"])
        n_runs = int(cfg["calibration_runs"])
        self.assertEqual(n_runs, 8)

        groups = ("HOOK_HOT",)
        metrics = ("L",)
        seeds = 200
        default_passes = 0
        config_passes = 0
        legacy_passes = 0

        for seed in range(seeds):
            rng = random.Random(seed)
            scores = [rng.gauss(70.0, 1.5) for _ in range(n_runs)]
            runs = [
                {"HOOK_HOT": {"L": {"point": s, "opt": s, "pes": s, "error_gate": False}}}
                for s in scores
            ]
            eps_default = {"HOOK_HOT": {"L": score_mod.compute_epsilon(scores)}}
            eps_config = {
                "HOOK_HOT": {
                    "L": score_mod.compute_epsilon(
                        scores,
                        min_epsilon=cfg_min_eps,
                        iqr_multiplier=cfg_multiplier,
                    )
                }
            }
            eps_legacy = {"HOOK_HOT": {"L": score_mod.compute_epsilon(scores, iqr_multiplier=1.5)}}

            if not score_mod.calibration_pair_check(runs, eps_default, groups=groups, metrics=metrics):
                default_passes += 1
            if not score_mod.calibration_pair_check(runs, eps_config, groups=groups, metrics=metrics):
                config_passes += 1
            if not score_mod.calibration_pair_check(runs, eps_legacy, groups=groups, metrics=metrics):
                legacy_passes += 1

        self.assertGreaterEqual(
            default_passes / seeds,
            0.90,
            f"default compute_epsilon passed only {default_passes}/{seeds} seeds",
        )
        self.assertGreaterEqual(
            config_passes / seeds,
            0.90,
            f"config.json iqr_multiplier={cfg_multiplier} passed only {config_passes}/{seeds} seeds",
        )
        self.assertLess(
            legacy_passes / seeds,
            0.50,
            f"legacy 1.5x IQR passed {legacy_passes}/{seeds} seeds",
        )

    def test_short_benchmark_disturbed_round_passes_calibration_and_catches_uniform_slowdown(self) -> None:
        """Issue #255: a burst in one round of a short benchmark must not fail calibration,
        must not widen eps artificially, and a uniform slowdown across rounds must still regress.
        """
        by_group = {"ASSETS": ["assets_record"]}
        selected = {("ASSETS", "L")}
        n_runs = 8
        rounds = 4
        per_round = 50

        def clean_round(seed: int, scale: float = 1.0) -> list[float]:
            rng = random.Random(seed)
            # Short Rust benchmark (~9.0 ms median, ~9.4 ms p95).
            return [scale * (0.0089 + rng.uniform(0.0, 0.0005)) for _ in range(per_round)]

        def burst_round(seed: int) -> list[float]:
            # 30 of 50 samples hit by a short clustered host burst (~15-21 ms).
            base = clean_round(seed)
            for idx in range(10, 40):
                base[idx] = 0.015 + 0.0002 * (idx - 10)
            return base

        run_records_round: list[dict[str, dict[str, object]]] = []
        run_records_flat: list[dict[str, dict[str, object]]] = []
        for run_idx in range(n_runs):
            r_lists = [clean_round(100 * run_idx + r) for r in range(rounds)]
            if run_idx == 6:
                r_lists[1] = burst_round(999)
            flat = [v for r in r_lists for v in r]
            run_records_round.append(
                {
                    "assets_record": {
                        "exit_ok": True,
                        "digest_ok": True,
                        "samples": {"L": flat},
                        "round_samples": {"L": r_lists},
                    }
                }
            )
            run_records_flat.append(
                {
                    "assets_record": {
                        "exit_ok": True,
                        "digest_ok": True,
                        "samples": {"L": flat},
                    }
                }
            )

        # Flat/pooled scoring reproduces the #255 failure on the single disturbed run.
        pooled_all = [v for rec in run_records_flat for v in rec["assets_record"]["samples"]["L"]]
        flat_anchors = {"assets_record": {"L": score_mod.anchors_from_samples(pooled_all, "L")}}
        flat_cats = [
            score_mod.score_categories(by_group, rec, flat_anchors, selected)[0]
            for rec in run_records_flat
        ]
        flat_eps = {"ASSETS": {"L": score_mod.compute_epsilon([c["ASSETS"]["L"]["point"] for c in flat_cats])}}
        flat_failures = score_mod.calibration_pair_check(flat_cats, flat_eps, groups=("ASSETS",), metrics=("L",))
        self.assertTrue(
            any(f["kind"] == "false_regression" for f in flat_failures),
            "expected pooled p95 to fail on the single disturbed round",
        )

        # Round-aware scoring passes calibration cleanly with eps kept at the 2.0 floor.
        pooled_rounds = [
            r
            for rec in run_records_round
            for r in rec["assets_record"]["round_samples"]["L"]
        ]
        round_anchors = {"assets_record": {"L": score_mod.anchors_from_rounds(pooled_rounds, "L")}}
        round_cats = [
            score_mod.score_categories(by_group, rec, round_anchors, selected)[0]
            for rec in run_records_round
        ]
        round_eps_val = score_mod.compute_epsilon([c["ASSETS"]["L"]["point"] for c in round_cats])
        self.assertAlmostEqual(round_eps_val, 2.0, places=9)
        round_eps = {"ASSETS": {"L": round_eps_val}}
        round_failures = score_mod.calibration_pair_check(round_cats, round_eps, groups=("ASSETS",), metrics=("L",))
        self.assertEqual(round_failures, [])

        # Build baseline from a clean run and test regression vs single-round burst.
        baseline_scores = {g: {m: 70.0 for m in score_mod.METRICS} for g in score_mod.GROUPS}
        epsilons = {g: {m: 2.0 for m in score_mod.METRICS} for g in score_mod.GROUPS}
        baseline_scores["ASSETS"]["L"] = float(round_cats[0]["ASSETS"]["L"]["point"])
        epsilons["ASSETS"]["L"] = round_eps_val

        # A scan with a burst confined to 1 of 4 rounds must not falsely regress or raise.
        burst_scan = {
            "assets_record": {
                "exit_ok": True,
                "digest_ok": True,
                "samples": {"L": run_records_round[6]["assets_record"]["samples"]["L"]},
                "round_samples": {"L": run_records_round[6]["assets_record"]["round_samples"]["L"]},
            }
        }
        burst_cats, _ = score_mod.score_categories(by_group, burst_scan, round_anchors, selected)
        burst_verdict = score_mod.evaluate_policy(burst_cats, baseline_scores, epsilons, selected)
        self.assertEqual(burst_verdict["exit_code"], 0)
        self.assertEqual(burst_verdict["regressed"], [])
        self.assertEqual(burst_verdict["raised"], [])

        # A genuine uniform slowdown (+25% across all 4 rounds) must still fail the gate.
        slow_rounds = [clean_round(500 + r, scale=1.25) for r in range(rounds)]
        slow_scan = {
            "assets_record": {
                "exit_ok": True,
                "digest_ok": True,
                "samples": {"L": [v for r in slow_rounds for v in r]},
                "round_samples": {"L": slow_rounds},
            }
        }
        slow_cats, _ = score_mod.score_categories(by_group, slow_scan, round_anchors, selected)
        slow_verdict = score_mod.evaluate_policy(slow_cats, baseline_scores, epsilons, selected)
        self.assertEqual(slow_verdict["exit_code"], 1)
        self.assertEqual(slow_verdict["regressed"], ["ASSETS.L"])
        self.assertEqual(slow_verdict["updated_scores"], baseline_scores)

        # Single-round input falls back to within-round order-stat bounds.
        one_round = score_mod.summarize_round_metric([clean_round(77) * 4], "L")
        flat_equiv = score_mod.summarize_metric(clean_round(77) * 4, "L")
        self.assertEqual(one_round, flat_equiv)

    def test_policy_regression_blocks_raises_even_if_composite_rises(self) -> None:
        baseline_scores = {g: {m: 70.0 for m in score_mod.METRICS} for g in score_mod.GROUPS}
        epsilons = {g: {m: 2.0 for m in score_mod.METRICS} for g in score_mod.GROUPS}
        measured = {
            g: {
                m: {"point": 90.0, "opt": 91.0, "pes": 89.0, "error_gate": False, "worst_benchmark": "b"}
                for m in score_mod.METRICS
            }
            for g in score_mod.GROUPS
        }
        # Only INIT.L (smallest weight 0.04 * 0.50 = 0.02) regresses while everything else jumps +20.
        measured["INIT"]["L"] = {"point": 60.0, "opt": 65.0, "pes": 58.0, "error_gate": False, "worst_benchmark": "init_fresh"}

        selected = {(g, m) for g in score_mod.GROUPS for m in score_mod.METRICS}
        comp = score_mod.compute_composite(measured)
        self.assertGreater(comp, 85.0)

        verdict = score_mod.evaluate_policy(measured, baseline_scores, epsilons, selected)
        self.assertEqual(verdict["exit_code"], 1)
        self.assertEqual(verdict["regressed"], ["INIT.L"])
        self.assertEqual(verdict["raised"], [])
        self.assertFalse(verdict["changed"])
        self.assertEqual(verdict["updated_scores"], baseline_scores)

    def test_policy_raise_and_never_lower(self) -> None:
        baseline_scores = {g: {m: 70.0 for m in score_mod.METRICS} for g in score_mod.GROUPS}
        epsilons = {g: {m: 2.0 for m in score_mod.METRICS} for g in score_mod.GROUPS}
        measured = {
            g: {
                m: {"point": 69.2, "opt": 70.5, "pes": 68.5, "error_gate": False, "worst_benchmark": "b"}
                for m in score_mod.METRICS
            }
            for g in score_mod.GROUPS
        }
        # INIT.L clearly improved: pes 74.0 > 70.0 + 2.0 -> raised to point 75.5.
        measured["INIT"]["L"] = {"point": 75.5, "opt": 77.0, "pes": 74.0, "error_gate": False, "worst_benchmark": "init_fresh"}

        selected = {("INIT", m) for m in score_mod.METRICS}
        verdict = score_mod.evaluate_policy(measured, baseline_scores, epsilons, selected)
        self.assertEqual(verdict["exit_code"], 0)
        self.assertEqual(verdict["regressed"], [])
        self.assertEqual(verdict["raised"], ["INIT.L"])
        self.assertTrue(verdict["changed"])
        self.assertEqual(verdict["updated_scores"]["INIT"]["L"], 75.5)
        # Other INIT metrics had point 69.2 < 70.0 within noise -> NEVER lowered!
        self.assertEqual(verdict["updated_scores"]["INIT"]["U"], 70.0)
        self.assertEqual(verdict["updated_scores"]["INIT"]["M"], 70.0)
        self.assertEqual(verdict["updated_scores"]["INIT"]["IO"], 70.0)
        # Unselected categories marked 'not measured' and untouched.
        self.assertEqual(verdict["verdicts"]["ASSETS"]["L"]["status"], "not measured")
        self.assertEqual(verdict["updated_scores"]["ASSETS"]["L"], 70.0)

    def test_selector_parsing(self) -> None:
        self.assertEqual(len(score_mod.parse_selectors(None, quick=False)), 32)
        quick_sel = score_mod.parse_selectors(None, quick=True)
        self.assertEqual(len(quick_sel), 28)
        self.assertFalse(any(g == "SUITE" for g, _ in quick_sel))

        init_sel = score_mod.parse_selectors("INIT")
        self.assertEqual(init_sel, {("INIT", m) for m in score_mod.METRICS})
        mixed_sel = score_mod.parse_selectors("INIT.L, ASSETS.IO")
        self.assertEqual(mixed_sel, {("INIT", "L"), ("ASSETS", "IO")})

        for bad in ("NOPE", "INIT.NOPE", "INIT.L.X", "", "INIT,"):
            with self.assertRaises(score_mod.SelectorError):
                score_mod.parse_selectors(bad)
        with self.assertRaises(score_mod.SelectorError):
            score_mod.parse_selectors("INIT", quick=True)


class BaselineSchemaAndStoreTests(unittest.TestCase):
    def test_v4_valid_and_all_seven_bad_records(self) -> None:
        valid = _make_valid_baseline()
        self.assertEqual(base_mod.validate_baseline_record(valid), [])
        self.assertEqual(base_mod.validate_baseline_jsonschema(valid), [])

        bad_cases = []
        # 1. history array
        c1 = copy.deepcopy(valid)
        c1["history"] = []
        bad_cases.append(("history array", c1))
        # 2. score of 100.5
        c2 = copy.deepcopy(valid)
        c2["scores"]["INIT"]["L"] = 100.5
        bad_cases.append(("score 100.5", c2))
        # 3. no SUITE
        c3 = copy.deepcopy(valid)
        del c3["scores"]["SUITE"]
        bad_cases.append(("no SUITE", c3))
        # 4. SUITE with no IO
        c4 = copy.deepcopy(valid)
        del c4["scores"]["SUITE"]["IO"]
        bad_cases.append(("SUITE without IO", c4))
        # 5. extra group
        c5 = copy.deepcopy(valid)
        c5["scores"]["EXTRA"] = {"L": 50.0, "U": 50.0, "M": 50.0, "IO": 50.0}
        bad_cases.append(("extra group", c5))
        # 6. short commit
        c6 = copy.deepcopy(valid)
        c6["commit"] = "d087513"
        bad_cases.append(("short commit", c6))
        # 7. schema_version: 2
        c7 = copy.deepcopy(valid)
        c7["schema_version"] = 2
        bad_cases.append(("schema_version 2", c7))

        for label, rec in bad_cases:
            std_errs = base_mod.validate_baseline_record(rec)
            js_errs = base_mod.validate_baseline_jsonschema(rec)
            self.assertTrue(std_errs, f"stdlib validator accepted: {label}")
            self.assertTrue(js_errs, f"jsonschema accepted: {label}")
            if jsonschema is not None:
                self.assertTrue(
                    any("jsonschema" in e for e in js_errs),
                    f"jsonschema error hidden behind stdlib validator: {label}",
                )

    @unittest.skipUnless(jsonschema is not None, "jsonschema not installed")
    def test_v4_direct_jsonschema_draft202012_validator(self) -> None:
        schema = json.loads((PERF_DIR / "baseline.schema.json").read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema)

        valid = _make_valid_baseline()
        self.assertEqual(list(validator.iter_errors(valid)), [])

        bad_cases = []
        c1 = copy.deepcopy(valid)
        c1["history"] = []
        bad_cases.append(("history array", c1))
        c2 = copy.deepcopy(valid)
        c2["scores"]["INIT"]["L"] = 100.5
        bad_cases.append(("score 100.5", c2))
        c3 = copy.deepcopy(valid)
        del c3["scores"]["SUITE"]
        bad_cases.append(("no SUITE", c3))
        c4 = copy.deepcopy(valid)
        del c4["scores"]["SUITE"]["IO"]
        bad_cases.append(("SUITE without IO", c4))
        c5 = copy.deepcopy(valid)
        c5["scores"]["EXTRA"] = {"L": 50.0, "U": 50.0, "M": 50.0, "IO": 50.0}
        bad_cases.append(("extra group", c5))
        c6 = copy.deepcopy(valid)
        c6["commit"] = "d087513"
        bad_cases.append(("short commit", c6))
        c7 = copy.deepcopy(valid)
        c7["schema_version"] = 2
        bad_cases.append(("schema_version 2", c7))

        for label, rec in bad_cases:
            direct_errors = list(validator.iter_errors(rec))
            self.assertTrue(direct_errors, f"Draft202012Validator accepted: {label}")

    def test_validator_never_echoes_untrusted_key_names(self) -> None:
        bad = _make_valid_baseline()
        bad["SECRET_TOP_KEY"] = 1
        bad["scores"]["SECRET_GROUP_KEY"] = {"L": 1.0, "U": 1.0, "M": 1.0, "IO": 1.0}
        bad["scores"]["INIT"]["SECRET_METRIC_KEY"] = 1.0

        std_joined = " ".join(base_mod.validate_baseline_record(bad))
        js_joined = " ".join(base_mod.validate_baseline_jsonschema(bad))
        for secret in ("SECRET_TOP_KEY", "SECRET_GROUP_KEY", "SECRET_METRIC_KEY"):
            self.assertNotIn(secret, std_joined)
            self.assertNotIn(secret, js_joined)

    def test_atomic_write_leaves_no_temp_files_and_preserves_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "baseline.json"
            rec = _make_valid_baseline()
            base_mod.save_baseline(target, rec)
            self.assertEqual(base_mod.load_baseline(target), rec)
            self.assertEqual([p.name for p in Path(d).iterdir()], ["baseline.json"])

            orig_bytes = target.read_bytes()
            with self.assertRaises(TypeError):
                base_mod.atomic_write_json(target, {"bad": object()})
            self.assertEqual(target.read_bytes(), orig_bytes)
            self.assertEqual([p.name for p in Path(d).iterdir()], ["baseline.json"])


class SamplerHelpersTests(unittest.TestCase):
    def test_rotate_benchmarks_across_4_rounds(self) -> None:
        items = [{"id": f"b{i}"} for i in range(8)]
        orders = [[b["id"] for b in samp_mod.rotate_benchmarks(items, r, 4)] for r in range(4)]
        self.assertEqual(orders[0][0], "b0")
        self.assertEqual(orders[1][0], "b2")
        self.assertEqual(orders[2][0], "b4")
        self.assertEqual(orders[3][0], "b6")
        for order in orders:
            self.assertEqual(sorted(order), sorted(b["id"] for b in items))

    def test_prune_run_dirs_keeps_newest_3(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            runs = Path(d) / "runs"
            runs.mkdir()
            for idx in range(5):
                sub = runs / f"20260101-00000{idx}-scan"
                sub.mkdir()
                ts = 1_767_225_600 + idx * 10
                os.utime(sub, (ts, ts))
            removed = samp_mod.prune_run_dirs(runs, keep=3)
            self.assertEqual(len(removed), 2)
            remaining = sorted(p.name for p in runs.iterdir())
            self.assertEqual(
                remaining,
                ["20260101-000002-scan", "20260101-000003-scan", "20260101-000004-scan"],
            )

    def test_build_hyperfine_command_flags(self) -> None:
        cmd = samp_mod.build_hyperfine_command(
            Path("/opt/ru"),
            ["python3", "script.py"],
            runs=50,
            warmup=2,
            export_json=Path("/tmp/out.json"),
            stdin_path=Path("/tmp/in.json"),
            prepare_cmd="python3 fixtures.py reset init_fresh /tmp/fix",
        )
        self.assertEqual(cmd[0], "hyperfine")
        self.assertIn("-N", cmd)
        self.assertIn("--ignore-failure", cmd)
        self.assertIn("--input", cmd)
        self.assertIn("--prepare", cmd)
        self.assertIn("--export-json", cmd)
        self.assertIn("/opt/ru python3 script.py", cmd[-1])

    def test_parse_ru_lines_rejects_malformed(self) -> None:
        rows = samp_mod.parse_ru_lines("10 20 1500 4096 512 8 0\n")
        self.assertEqual(rows[0]["utime_us"], 10)
        self.assertEqual(rows[0]["exit"], 0)
        with self.assertRaises(samp_mod.HarnessError):
            samp_mod.parse_ru_lines("10 20 1500\n")
        with self.assertRaises(samp_mod.HarnessError):
            samp_mod.parse_ru_lines("10 20 nope 4096 512 8 0\n")

    def test_bind_fd3_no_double_close_and_restores_prior_fd3(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fd3-test-") as d:
            log1 = Path(d) / "log1"
            log2 = Path(d) / "log2"

            # Ensure fd 3 is closed before testing the unbound case.
            try:
                os.close(3)
            except OSError:
                pass
            closed_fds: list[int] = []
            real_close = os.close

            def tracking_close(fd: int) -> None:
                closed_fds.append(fd)
                real_close(fd)

            with mock.patch("os.close", side_effect=tracking_close):
                with samp_mod.bind_fd3(log1):
                    os.write(3, b"one\n")
            self.assertEqual(closed_fds.count(3), 1)
            self.assertEqual(log1.read_text(encoding="utf-8"), "one\n")

            # Nested bind_fd3 must restore the outer fd 3 cleanly.
            with samp_mod.bind_fd3(log1):
                os.write(3, b"outer1\n")
                with samp_mod.bind_fd3(log2):
                    os.write(3, b"inner\n")
                os.write(3, b"outer2\n")
            self.assertEqual(log1.read_text(encoding="utf-8"), "outer1\nouter2\n")
            self.assertEqual(log2.read_text(encoding="utf-8"), "inner\n")

    def test_sample_benchmarks_real_ru_and_fake_hyperfine_shim(self) -> None:
        cfg = json.loads((PERF_DIR / "config.json").read_text(encoding="utf-8"))
        expected = json.loads((PERF_DIR / "expected.json").read_text(encoding="utf-8"))
        bench = dict(next(b for b in cfg["benchmarks"] if b["id"] == "capture_schema"))
        bench["runs"] = 4
        bench["warmup"] = 1

        with tempfile.TemporaryDirectory(prefix="real-sample-") as d:
            tmp = Path(d)
            ru_bin = tmp / "ru"
            compile_res = subprocess.run(
                ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", "-o", str(ru_bin), str(PERF_DIR / "ru.c")],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(compile_res.returncode, 0, compile_res.stderr)

            # Fake hyperfine shim that genuinely invokes the trailing `ru ...` command with fd 3.
            fake_hf = tmp / "hyperfine"
            fake_hf.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, shlex, subprocess, sys, time\n"
                "if '--version' in sys.argv:\n"
                "    print('hyperfine 1.19.0')\n"
                "    sys.exit(0)\n"
                "runs = int(sys.argv[sys.argv.index('--runs') + 1])\n"
                "warmup = int(sys.argv[sys.argv.index('--warmup') + 1])\n"
                "out = sys.argv[sys.argv.index('--export-json') + 1]\n"
                "cmd = shlex.split(sys.argv[-1])\n"
                "drop = int(os.environ.get('FAKE_HF_DROP_WARMUPS', '0'))\n"
                "for _ in range(max(0, warmup - drop)):\n"
                "    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(3,))\n"
                "times = []\n"
                "for _ in range(runs):\n"
                "    t0 = time.perf_counter()\n"
                "    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(3,))\n"
                "    times.append(max(1e-6, time.perf_counter() - t0))\n"
                "open(out, 'w', encoding='utf-8').write(json.dumps({'results': [{'times': times}]}))\n",
                encoding="utf-8",
            )
            fake_hf.chmod(fake_hf.stat().st_mode | stat.S_IXUSR)

            project = tmp / "project"
            home = tmp / "home"
            claude_dir = home / ".claude"
            project.mkdir(parents=True)
            claude_dir.mkdir(parents=True)
            fixture_info = {
                "root": str(tmp),
                "home": str(home),
                "claude_dir": str(claude_dir),
                "project": str(project),
            }

            run_dir = tmp / "run_ok"
            run_dir.mkdir()
            samples = samp_mod.sample_benchmarks(
                [bench],
                fixture_info=fixture_info,
                plugin_src=PLUGIN_SRC,
                expected_benchmarks=expected["benchmarks"],
                ru_bin=ru_bin,
                run_dir=run_dir,
                rounds=2,
                hyperfine_bin=str(fake_hf),
            )
            rec = samples["capture_schema"]
            self.assertTrue(rec["probe_exit_ok"])
            self.assertTrue(rec["digest_ok"])
            self.assertTrue(rec["exit_ok"])
            self.assertEqual(rec["exits"], [0, 0, 0, 0])
            for m in score_mod.METRICS:
                self.assertEqual(len(rec["samples"][m]), 4)
                self.assertEqual(len(rec["round_samples"][m]), 2)
                self.assertEqual([len(r) for r in rec["round_samples"][m]], [2, 2])
                self.assertEqual([v for r in rec["round_samples"][m] for v in r], rec["samples"][m])
            self.assertTrue(all(v > 0 for v in rec["samples"]["M"]))
            self.assertTrue(all(v > 0 for v in rec["samples"]["IO"]))
            # Verify raw ru log contains warmup + runs_per_round = 3 lines per round (sliced to 2).
            r0_lines = samp_mod.parse_ru_lines((run_dir / "raw" / "r0_capture_schema.ru.log").read_text(encoding="utf-8"))
            self.assertEqual(len(r0_lines), 3)

            # Verify per-run exit gate trips when expected_exit mismatches.
            bad_exit_bench = dict(bench, expected_exit=99)
            run_bad_exit = tmp / "run_bad_exit"
            run_bad_exit.mkdir()
            bad_samples = samp_mod.sample_benchmarks(
                [bad_exit_bench],
                fixture_info=fixture_info,
                plugin_src=PLUGIN_SRC,
                expected_benchmarks=expected["benchmarks"],
                ru_bin=ru_bin,
                run_dir=run_bad_exit,
                rounds=2,
                hyperfine_bin=str(fake_hf),
            )
            self.assertFalse(bad_samples["capture_schema"]["exit_ok"])

            # Verify line-count check raises HarnessError if ru writes fewer lines than warmup + runs.
            run_bad_lines = tmp / "run_bad_lines"
            run_bad_lines.mkdir()
            drop_bench = dict(bench, env={"FAKE_HF_DROP_WARMUPS": "1"})
            with self.assertRaises(samp_mod.HarnessError):
                samp_mod.sample_benchmarks(
                    [drop_bench],
                    fixture_info=fixture_info,
                    plugin_src=PLUGIN_SRC,
                    expected_benchmarks=expected["benchmarks"],
                    ru_bin=ru_bin,
                    run_dir=run_bad_lines,
                    rounds=2,
                    hyperfine_bin=str(fake_hf),
                )


class ScanCliSyntheticTests(unittest.TestCase):
    """End-to-end scan.py tests using synthetic samples & a local fake hyperfine 1.19.0 shim."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="scan-cli-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.state = self.tmp / "state"
        self.state.mkdir()

        # Build a fake executable ru binary and fake hyperfine 1.19.0 script.
        self.fake_ru = self.tmp / "ru"
        self.fake_ru.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_ru.chmod(self.fake_ru.stat().st_mode | stat.S_IXUSR)

        self.fake_hf = self.tmp / "hyperfine"
        self.fake_hf.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('hyperfine 1.19.0')\n"
            "    sys.exit(0)\n"
            "runs = int(sys.argv[sys.argv.index('--runs') + 1])\n"
            "warmup = int(sys.argv[sys.argv.index('--warmup') + 1])\n"
            "out = sys.argv[sys.argv.index('--export-json') + 1]\n"
            "val = float(os.environ.get('FAKE_CANARY_S', '0.020'))\n"
            "open(out, 'w').write(json.dumps({'results': [{'times': [val] * runs}]}))\n"
            "for _ in range(warmup + runs):\n"
            "    os.write(3, b'1000 500 5000 4096 512 10 0\\n')\n",
            encoding="utf-8",
        )
        self.fake_hf.chmod(self.fake_hf.stat().st_mode | stat.S_IXUSR)

        self.cfg = json.loads((PERF_DIR / "config.json").read_text(encoding="utf-8"))
        self.cfg_sha = base_mod.file_sha256(PERF_DIR / "config.json")
        self.fp_hash, self.fp_facts = fp_mod.host_fingerprint(hyperfine_bin=str(self.fake_hf))

        # Write a valid calibration.json matching this host's fingerprint & config_sha256.
        anchors = {
            b["id"]: {
                "L": {"g": 0.015, "k": 0.120, "p50": 0.030, "p95": 0.030},
                "U": {"g": 5000.0, "k": 40000.0, "p50": 10000.0, "p95": 10000.0},
                "M": {"g": 5000.0, "k": 40000.0, "p50": 10000.0, "p95": 10000.0},
                "IO": {"g": 2000.0, "k": 16000.0, "p50": 4000.0, "p95": 4000.0},
            }
            for b in self.cfg["benchmarks"]
        }
        calib = {
            "schema_version": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "runs": 8,
            "fingerprint": self.fp_hash,
            "fingerprint_facts": self.fp_facts,
            "config_sha256": self.cfg_sha,
            "canary": {"runs": 20, "median_s": 0.020, "p95_s": 0.022},
            "anchors": anchors,
            "epsilons": {g: {m: 2.0 for m in score_mod.METRICS} for g in score_mod.GROUPS},
        }
        self.calib_file = self.state / "calibration.json"
        base_mod.save_calibration(self.calib_file, calib)
        self.calib_sha = base_mod.file_sha256(self.calib_file)

        # Baseline with steady score ~66.67 (at v=0.030, g=0.015, k=0.120 -> ln(4)/ln(8) = 2/3 -> 66.6667).
        steady = score_mod.sub_score(0.030, 0.015, 0.120)
        self.base_file = self.state / "baseline.json"
        base_mod.save_baseline(
            self.base_file,
            _make_valid_baseline(
                fp_hash=self.fp_hash,
                cfg_sha=self.cfg_sha,
                calib_sha=self.calib_sha,
                score_val=steady,
            ),
        )

    def _synthetic_sampler(self, overrides: dict[str, dict] | None = None):
        overrides = overrides or {}

        def fake_sample(benchmarks, **kwargs):
            rounds = int(kwargs.get("rounds", 4))
            out = {}
            for b in benchmarks:
                bid = b["id"]
                n = b["runs"]
                per_round = max(1, n // max(1, rounds))
                ov = overrides.get(bid, {})
                samples_map = {
                    "L": _uniform_samples(ov.get("L", 0.030), n),
                    "U": _uniform_samples(ov.get("U", 10000.0), n),
                    "M": _uniform_samples(ov.get("M", 10000.0), n),
                    "IO": _uniform_samples(ov.get("IO", 4000.0), n),
                }
                round_map = {
                    m: [vals[i * per_round : (i + 1) * per_round] for i in range(rounds)]
                    for m, vals in samples_map.items()
                }
                out[bid] = {
                    "id": bid,
                    "group": b["group"],
                    "expected_exit": 0,
                    "exit_ok": ov.get("exit_ok", True),
                    "digest_ok": ov.get("digest_ok", True),
                    "samples": samples_map,
                    "round_samples": round_map,
                }
            return out

        return fake_sample

    def test_run_reports_fixture_error_without_changing_baseline(self) -> None:
        original = self.base_file.read_bytes()
        plugin = self.tmp / "plugin"
        plugin.mkdir()
        (plugin / ".git").write_text(f"gitdir: {self.tmp}/missing\n", encoding="utf-8")
        stderr = io.StringIO()
        with mock.patch("os.getloadavg", return_value=(0.1, 0.1, 0.1)), mock.patch("sys.stderr", stderr):
            rc = scan_mod.main([
                "run", "--src", str(plugin), "--state-dir", str(self.state),
                "--ru", str(self.fake_ru), "--hyperfine", str(self.fake_hf), "--commit", "f" * 40,
            ])

        self.assertEqual(rc, 2)
        warning, error = stderr.getvalue().splitlines()
        self.assertIn(f"the baseline is stale: its commit {'a' * 12} is not in the history of {'f' * 12}", warning)
        self.assertEqual(error, "perf scan error: Git could not read the plugin repository")
        self.assertEqual(self.base_file.read_bytes(), original)

    def test_v3_missing_ru_and_fingerprint_mismatch_and_v6_nope(self) -> None:
        orig_hash = base_mod.file_sha256(self.base_file)

        # Missing ru binary -> exit 2.
        with mock.patch("sys.stderr", io.StringIO()):
            rc = scan_mod.main(
                ["run", "--state-dir", str(self.state), "--ru", str(self.tmp / "nope-ru"), "--hyperfine", str(self.fake_hf)]
            )
        self.assertEqual(rc, 2)
        self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)

        # Unknown selector -> exit 2.
        with mock.patch("sys.stderr", io.StringIO()):
            rc_nope = scan_mod.main(
                ["run", "--state-dir", str(self.state), "--ru", str(self.fake_ru), "--hyperfine", str(self.fake_hf), "--only", "NOPE"]
            )
        self.assertEqual(rc_nope, 2)
        self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)

        # Fingerprint mismatch -> exit 2.
        bad_base = json.loads(self.base_file.read_text(encoding="utf-8"))
        bad_base["fingerprint"] = ("0" if self.fp_hash[0] != "0" else "f") + self.fp_hash[1:]
        base_mod.save_baseline(self.base_file, bad_base)
        bad_hash = base_mod.file_sha256(self.base_file)
        with mock.patch("sys.stderr", io.StringIO()):
            rc_fp = scan_mod.main(
                ["run", "--state-dir", str(self.state), "--ru", str(self.fake_ru), "--hyperfine", str(self.fake_hf)]
            )
        self.assertEqual(rc_fp, 2)
        self.assertEqual(base_mod.file_sha256(self.base_file), bad_hash)

    def _fake_clock(self):
        now = [0.0]
        slept: list[float] = []
        last_t = [0.0]
        stalled = [0]

        def fake_monotonic() -> float:
            if now[0] == last_t[0]:
                stalled[0] += 1
                if stalled[0] > 100:
                    raise AssertionError("load check looped without advancing the clock")
            else:
                last_t[0] = now[0]
                stalled[0] = 1
            return now[0]

        def fake_sleep(seconds: float) -> None:
            slept.append(seconds)
            now[0] += seconds

        # The tests replace the name `time` in scan.py only. Patching time.sleep itself would also
        # change it for subprocess, which sleeps while it waits for a child (#218).
        return slept, types.SimpleNamespace(monotonic=fake_monotonic, sleep=fake_sleep)

    def test_load_check_waits_for_own_load_to_settle(self) -> None:
        loads = [(1.36, 1.29, 0.87), (1.05, 1.2, 0.9), (0.95, 1.1, 0.9)]
        slept, clock = self._fake_clock()
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch("os.getloadavg", side_effect=loads), mock.patch.object(scan_mod, "time", clock), mock.patch(
            "sys.stdout", out_buf
        ), mock.patch("sys.stderr", err_buf):
            self.assertEqual(scan_mod._check_load_average(1.0), 0.95)
        self.assertEqual(len(slept), 2)
        self.assertTrue(all(0.0 < s <= scan_mod.LOAD_POLL_S for s in slept))
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(
            err_buf.getvalue().splitlines(),
            ["perf scan: waiting up to 180 s for the 1-minute load average to drop to the limit"],
        )

    def test_load_check_returns_at_limit_without_sleeping(self) -> None:
        slept, clock = self._fake_clock()
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch("os.getloadavg", return_value=(1.0, 1.0, 1.0)), mock.patch.object(scan_mod, "time", clock), mock.patch(
            "sys.stdout", out_buf
        ), mock.patch("sys.stderr", err_buf):
            self.assertEqual(scan_mod._check_load_average(1.0), 1.0)
        self.assertEqual(slept, [])
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(err_buf.getvalue(), "")

    def test_load_check_fails_when_host_stays_busy(self) -> None:
        slept, clock = self._fake_clock()
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch("os.getloadavg", return_value=(1.50, 1.4, 1.2)), mock.patch.object(scan_mod, "time", clock), mock.patch(
            "sys.stdout", out_buf
        ), mock.patch("sys.stderr", err_buf):
            with self.assertRaises(scan_mod.EnvironmentErrorExit2) as ctx:
                scan_mod._check_load_average(1.0)
        self.assertEqual(sum(slept), scan_mod.LOAD_SETTLE_S)
        self.assertTrue(slept)
        self.assertLessEqual(max(slept), scan_mod.LOAD_POLL_S)
        self.assertIn("after waiting 180 s", str(ctx.exception))
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(
            err_buf.getvalue().splitlines(),
            ["perf scan: waiting up to 180 s for the 1-minute load average to drop to the limit"],
        )

    def test_load_check_fails_when_getloadavg_errors_mid_wait(self) -> None:
        slept, clock = self._fake_clock()
        err_buf = io.StringIO()
        with mock.patch(
            "os.getloadavg", side_effect=[(1.50, 1.4, 1.2), OSError("loadavg unavailable")]
        ), mock.patch.object(scan_mod, "time", clock), mock.patch("sys.stderr", err_buf):
            with self.assertRaises(scan_mod.EnvironmentErrorExit2) as ctx:
                scan_mod._check_load_average(1.0)
        self.assertEqual(len(slept), 1)
        self.assertIn("cannot read host load average", str(ctx.exception))

    def test_invalid_commit_fails_before_load_check_in_init_and_run(self) -> None:
        orig_hash = base_mod.file_sha256(self.base_file)
        runs_dir = self.state / "runs"
        cases = [
            ["init", "--force", "--commit", "not-a-sha"],
            ["run", "--commit", "not-a-sha"],
        ]
        for prefix in cases:
            err_buf = io.StringIO()
            sleep = mock.Mock(side_effect=AssertionError("unexpected sleep before --commit check"))
            clock = types.SimpleNamespace(monotonic=time.monotonic, sleep=sleep)
            with mock.patch("os.getloadavg", return_value=(9.0, 9.0, 9.0)) as getloadavg, mock.patch.object(
                scan_mod, "time", clock
            ), mock.patch("sys.stderr", err_buf):
                rc = scan_mod.main(
                    prefix
                    + [
                        "--state-dir",
                        str(self.state),
                        "--ru",
                        str(self.fake_ru),
                        "--hyperfine",
                        str(self.fake_hf),
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("invalid --commit SHA", err_buf.getvalue())
            getloadavg.assert_not_called()
            sleep.assert_not_called()
            self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)
            self.assertFalse(runs_dir.exists())

    def test_run_warns_when_the_baseline_lags_the_commit(self) -> None:
        repo = self.tmp / "history"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

        def git(*args: str) -> str:
            identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
            cmd = ["git", *identity, *args]
            return subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, check=True).stdout.strip()

        def commit(message: str) -> str:
            git("commit", "-q", "--allow-empty", "-m", message)
            return git("rev-parse", "HEAD")

        git("init", "-q", "-b", "main")
        first, second, third = (commit(name) for name in ("one", "two", "three"))

        def warning(baseline: str, head: str) -> str:
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                scan_mod._warn_stale_baseline(baseline, head, repo)
            return err_buf.getvalue()

        self.assertEqual(warning(third, third), "")
        self.assertIn(f"{second[:12]} is 1 commit behind {third[:12]}", warning(second, third))
        self.assertIn(f"{first[:12]} is 2 commits behind {third[:12]}", warning(first, third))
        self.assertIn(f"is not in the history of {first[:12]}", warning(third, first))
        self.assertIn(f"is not in the history of {third[:12]}", warning("f" * 40, third))

        # Git sets GIT_DIR and others for its own hooks. The folder decides, and not the variables (#217).
        linked, other = self.tmp / "linked", self.tmp / "other"
        git("worktree", "add", "-q", "--detach", str(linked), second)
        git("init", "-q", str(other))
        git("-C", str(other), "commit", "-q", "--allow-empty", "-m", "other")
        redirects = {"GIT_DIR": f"{other}/.git", "GIT_WORK_TREE": str(other), "GIT_INDEX_FILE": f"{other}/.git/index",
                     "GIT_COMMON_DIR": f"{other}/.git", "GIT_OBJECT_DIRECTORY": f"{other}/.git/objects"}
        for variables in ({"GIT_DIR": redirects["GIT_DIR"]}, redirects):
            with self.subTest(variables=list(variables)), mock.patch.dict(os.environ, variables):
                self.assertEqual([scan_mod._git_head_sha(folder) for folder in (repo, linked)], [third, second])
                self.assertIn(f"{second[:12]} is 1 commit behind {third[:12]}", warning(second, third))

    def test_unfit_host_load_and_canary_drift_exit_2(self) -> None:
        orig_hash = base_mod.file_sha256(self.base_file)

        with mock.patch("os.getloadavg", return_value=(1.50, 1.0, 0.8)), mock.patch.object(
            scan_mod, "LOAD_SETTLE_S", 0.0
        ), mock.patch("sys.stderr", io.StringIO()):
            rc = scan_mod.main(
                ["run", "--state-dir", str(self.state), "--ru", str(self.fake_ru), "--hyperfine", str(self.fake_hf), "--only", "INIT"]
            )
            self.assertEqual(rc, 2)

        with mock.patch("os.getloadavg", return_value=(0.10, 0.10, 0.10)), mock.patch.dict(
            os.environ, {"FAKE_CANARY_S": "0.025"}  # 25% drift > 10%
        ), mock.patch("sys.stderr", io.StringIO()):
            rc = scan_mod.main(
                ["run", "--state-dir", str(self.state), "--ru", str(self.fake_ru), "--hyperfine", str(self.fake_hf), "--only", "INIT"]
            )
            self.assertEqual(rc, 2)

        self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)

    def test_v1_v2_v5_v6_synthetic_workflow(self) -> None:
        orig_hash = base_mod.file_sha256(self.base_file)

        with mock.patch("os.getloadavg", return_value=(0.10, 0.10, 0.10)), mock.patch.object(
            scan_mod, "_prepare_checked_fixtures", return_value={"root": str(self.tmp)}
        ):
            # V1: clean repeat scan exits 0, baseline hash unchanged.
            with mock.patch.object(samp_mod, "sample_benchmarks", side_effect=self._synthetic_sampler()), mock.patch(
                "sys.stdout", io.StringIO()
            ):
                rc = scan_mod.main(
                    ["run", "--state-dir", str(self.state), "--ru", str(self.fake_ru), "--hyperfine", str(self.fake_hf)]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)

            # V2: injected +50 ms delay in init_fresh -> exit 1, regressed == {INIT.L}, baseline unchanged.
            delayed_sampler = self._synthetic_sampler({"init_fresh": {"L": 0.080}, "init_idempotent": {"L": 0.080}})
            buf_path = self.tmp / "v2.json"
            with mock.patch.object(samp_mod, "sample_benchmarks", side_effect=delayed_sampler):
                with open(buf_path, "w", encoding="utf-8") as fh, mock.patch("sys.stdout", fh):
                    rc = scan_mod.main(
                        [
                            "run",
                            "--state-dir",
                            str(self.state),
                            "--ru",
                            str(self.fake_ru),
                            "--hyperfine",
                            str(self.fake_hf),
                            "--json",
                        ]
                    )
            self.assertEqual(rc, 1)
            self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)
            v2_report = json.loads(buf_path.read_text(encoding="utf-8"))
            self.assertEqual(v2_report["regressed"], ["INIT.L"])

            # V6: --only ASSETS on delayed tree exits 0 and reports INIT.* as not measured.
            v6_text = self.tmp / "v6.txt"
            with mock.patch.object(samp_mod, "sample_benchmarks", side_effect=delayed_sampler):
                with open(v6_text, "w", encoding="utf-8") as fh, mock.patch("sys.stdout", fh):
                    rc = scan_mod.main(
                        [
                            "run",
                            "--state-dir",
                            str(self.state),
                            "--ru",
                            str(self.fake_ru),
                            "--hyperfine",
                            str(self.fake_hf),
                            "--only",
                            "ASSETS",
                        ]
                    )
            self.assertEqual(rc, 0)
            text_out = v6_text.read_text(encoding="utf-8")
            for m in score_mod.METRICS:
                self.assertRegex(text_out, rf"INIT\.{m}\s+not measured")

            # V5: speed up INIT.L -> only INIT.L raised; every other mark identical byte-for-byte.
            before_scores = json.loads(self.base_file.read_text(encoding="utf-8"))["scores"]
            faster_sampler = self._synthetic_sampler({"init_fresh": {"L": 0.018}, "init_idempotent": {"L": 0.018}})
            with mock.patch.object(samp_mod, "sample_benchmarks", side_effect=faster_sampler):
                # --no-update must leave baseline untouched.
                with mock.patch("sys.stdout", io.StringIO()):
                    rc_noup = scan_mod.main(
                        [
                            "run",
                            "--state-dir",
                            str(self.state),
                            "--ru",
                            str(self.fake_ru),
                            "--hyperfine",
                            str(self.fake_hf),
                            "--only",
                            "INIT",
                            "--no-update",
                        ]
                    )
                self.assertEqual(rc_noup, 0)
                self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)

                # Without --no-update, INIT.L is raised and nothing else changes.
                with mock.patch("sys.stdout", io.StringIO()):
                    rc_up = scan_mod.main(
                        [
                            "run",
                            "--state-dir",
                            str(self.state),
                            "--ru",
                            str(self.fake_ru),
                            "--hyperfine",
                            str(self.fake_hf),
                            "--only",
                            "INIT",
                        ]
                    )
            self.assertEqual(rc_up, 0)
            after_scores = json.loads(self.base_file.read_text(encoding="utf-8"))["scores"]
            self.assertGreater(after_scores["INIT"]["L"], before_scores["INIT"]["L"])
            for g in score_mod.GROUPS:
                for m in score_mod.METRICS:
                    if (g, m) == ("INIT", "L"):
                        continue
                    self.assertEqual(json.dumps(after_scores[g][m]), json.dumps(before_scores[g][m]))

    def test_calibrate_init_and_quick_synthetic(self) -> None:
        fresh_state = self.tmp / "fresh-state"
        with mock.patch("os.getloadavg", return_value=(0.10, 0.10, 0.10)), mock.patch.object(
            scan_mod, "_prepare_checked_fixtures", return_value={"root": str(self.tmp)}
        ), mock.patch.object(samp_mod, "sample_benchmarks", side_effect=self._synthetic_sampler()):
            with mock.patch("sys.stdout", io.StringIO()):
                rc_cal = scan_mod.main(
                    [
                        "calibrate",
                        "--runs",
                        "2",
                        "--state-dir",
                        str(fresh_state),
                        "--ru",
                        str(self.fake_ru),
                        "--hyperfine",
                        str(self.fake_hf),
                    ]
                )
            self.assertEqual(rc_cal, 0)
            self.assertTrue((fresh_state / "calibration.json").is_file())

            with mock.patch("sys.stdout", io.StringIO()):
                rc_init = scan_mod.main(
                    [
                        "init",
                        "--state-dir",
                        str(fresh_state),
                        "--ru",
                        str(self.fake_ru),
                        "--hyperfine",
                        str(self.fake_hf),
                    ]
                )
            self.assertEqual(rc_init, 0)
            self.assertTrue((fresh_state / "baseline.json").is_file())
            self.assertEqual(base_mod.validate_baseline_jsonschema(base_mod.load_baseline(fresh_state / "baseline.json")), [])

            quick_out = io.StringIO()
            with mock.patch("sys.stdout", quick_out):
                rc_quick = scan_mod.main(
                    [
                        "run",
                        "--quick",
                        "--state-dir",
                        str(fresh_state),
                        "--ru",
                        str(self.fake_ru),
                        "--hyperfine",
                        str(self.fake_hf),
                    ]
                )
            self.assertEqual(rc_quick, 0)
            for m in score_mod.METRICS:
                self.assertRegex(quick_out.getvalue(), rf"SUITE\.{m}\s+not measured")

    def test_fixed_parser_error_never_echoes_user_input(self) -> None:
        hostile = "SECRET_TOKEN_XYZ_999"
        proc = subprocess.run(
            [sys.executable, str(PERF_DIR / "scan.py"), "--bogus-flag", hostile],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(hostile, proc.stderr)
        self.assertNotIn(hostile, proc.stdout)

    def test_internal_error_in_make_run_dir_exits_2_fixed_text_and_no_baseline_write(self) -> None:
        fresh_state = self.tmp / "h1-state"
        fresh_state.mkdir()
        shutil.copy(self.calib_file, fresh_state / "calibration.json")
        secret_path = "/secret/internal/path/boom"

        err_buf = io.StringIO()
        with mock.patch("os.getloadavg", return_value=(0.10, 0.10, 0.10)), mock.patch.object(
            samp_mod, "make_run_dir", side_effect=PermissionError(secret_path)
        ), mock.patch("sys.stderr", err_buf):
            rc = scan_mod.main(
                [
                    "init",
                    "--state-dir",
                    str(fresh_state),
                    "--ru",
                    str(self.fake_ru),
                    "--hyperfine",
                    str(self.fake_hf),
                ]
            )
        self.assertEqual(rc, 2)
        self.assertEqual(err_buf.getvalue().strip(), "perf scan error: internal harness failure")
        self.assertNotIn(secret_path, err_buf.getvalue())
        self.assertNotIn("Traceback", err_buf.getvalue())
        self.assertFalse((fresh_state / "baseline.json").exists())

    def test_baseline_saved_last_after_summary_and_prune(self) -> None:
        orig_hash = base_mod.file_sha256(self.base_file)
        faster_sampler = self._synthetic_sampler({"init_fresh": {"L": 0.018}, "init_idempotent": {"L": 0.018}})
        err_buf = io.StringIO()
        with mock.patch("os.getloadavg", return_value=(0.10, 0.10, 0.10)), mock.patch.object(
            scan_mod, "_prepare_checked_fixtures", return_value={"root": str(self.tmp)}
        ), mock.patch.object(samp_mod, "sample_benchmarks", side_effect=faster_sampler), mock.patch.object(
            samp_mod, "prune_run_dirs", side_effect=RuntimeError("/secret/prune/fail")
        ), mock.patch("sys.stderr", err_buf):
            rc = scan_mod.main(
                [
                    "run",
                    "--state-dir",
                    str(self.state),
                    "--ru",
                    str(self.fake_ru),
                    "--hyperfine",
                    str(self.fake_hf),
                    "--only",
                    "INIT",
                    "--commit",
                    "a" * 40,
                ]
            )
        self.assertEqual(rc, 2)
        self.assertEqual(err_buf.getvalue().strip(), "perf scan error: internal harness failure")
        self.assertNotIn("/secret/prune/fail", err_buf.getvalue())
        self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)

    def test_invalid_baseline_prints_fixed_text_without_leaking_keys(self) -> None:
        bad_base = json.loads(self.base_file.read_text(encoding="utf-8"))
        bad_base["SECRET_BASELINE_KEY"] = 123
        self.base_file.write_text(json.dumps(bad_base), encoding="utf-8")

        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            rc = scan_mod.main(
                [
                    "run",
                    "--state-dir",
                    str(self.state),
                    "--ru",
                    str(self.fake_ru),
                    "--hyperfine",
                    str(self.fake_hf),
                ]
            )
        self.assertEqual(rc, 2)
        self.assertEqual(err_buf.getvalue().strip(), "perf scan error: invalid baseline.json")
        self.assertNotIn("SECRET_BASELINE_KEY", err_buf.getvalue())

    def test_init_refuses_overwrite_without_force_and_overwrites_with_force(self) -> None:
        orig_hash = base_mod.file_sha256(self.base_file)
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            rc_refuse = scan_mod.main(
                [
                    "init",
                    "--state-dir",
                    str(self.state),
                    "--ru",
                    str(self.fake_ru),
                    "--hyperfine",
                    str(self.fake_hf),
                ]
            )
        self.assertEqual(rc_refuse, 2)
        self.assertIn("baseline.json already exists", err_buf.getvalue())
        self.assertNotIn(str(self.state), err_buf.getvalue())
        self.assertEqual(base_mod.file_sha256(self.base_file), orig_hash)

        out_buf = io.StringIO()
        new_commit = "f" * 40
        with mock.patch("os.getloadavg", return_value=(0.10, 0.10, 0.10)), mock.patch.object(
            scan_mod, "_prepare_checked_fixtures", return_value={"root": str(self.tmp)}
        ), mock.patch.object(samp_mod, "sample_benchmarks", side_effect=self._synthetic_sampler()), mock.patch(
            "sys.stdout", out_buf
        ):
            rc_force = scan_mod.main(
                [
                    "init",
                    "--force",
                    "--commit",
                    new_commit,
                    "--state-dir",
                    str(self.state),
                    "--ru",
                    str(self.fake_ru),
                    "--hyperfine",
                    str(self.fake_hf),
                ]
            )
        self.assertEqual(rc_force, 0)
        self.assertNotIn(str(self.state), out_buf.getvalue())
        updated = base_mod.load_baseline(self.base_file)
        self.assertEqual(updated["commit"], new_commit)

    def test_calibrate_reads_calibration_runs_from_config_and_omits_raw_paths(self) -> None:
        fresh_state = self.tmp / "cal-cfg-state"
        custom_cfg = copy.deepcopy(self.cfg)
        custom_cfg["calibration_runs"] = 2
        out_buf = io.StringIO()
        with mock.patch("os.getloadavg", return_value=(0.10, 0.10, 0.10)), mock.patch.object(
            scan_mod, "_load_config", return_value=(custom_cfg, self.cfg_sha)
        ), mock.patch.object(
            scan_mod, "_prepare_checked_fixtures", return_value={"root": str(self.tmp)}
        ), mock.patch.object(samp_mod, "sample_benchmarks", side_effect=self._synthetic_sampler()), mock.patch(
            "sys.stdout", out_buf
        ):
            rc = scan_mod.main(
                [
                    "calibrate",
                    "--state-dir",
                    str(fresh_state),
                    "--ru",
                    str(self.fake_ru),
                    "--hyperfine",
                    str(self.fake_hf),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertNotIn(str(fresh_state), out_buf.getvalue())
        calib = base_mod.load_calibration(fresh_state / "calibration.json")
        self.assertEqual(calib["runs"], 2)


if __name__ == "__main__":
    unittest.main()
