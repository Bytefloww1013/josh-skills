"""Host-dependent tests for the byte-stack performance scan that compile and run `ru` or sample the live host."""
from __future__ import annotations

import getpass
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PERF_DIR = ROOT / "tests" / "perf"
PLUGIN_SRC = ROOT / "plugins" / "byte-stack"

if str(PERF_DIR) not in sys.path:
    sys.path.insert(0, str(PERF_DIR))

import fingerprint as fp_mod
import sampler as samp_mod
import scoring as score_mod


class RuCase(unittest.TestCase):
    """Builds the `ru` launcher. test_byte_stack_perf_ru.py uses it too."""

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


class RuLauncherTests(RuCase):
    def test_ru_missing_args_exits_2(self) -> None:
        proc = subprocess.run([str(self.ru_bin)], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("usage: ru", proc.stderr)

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


class SamplerHelpersTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
