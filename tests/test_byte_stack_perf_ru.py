"""Tests that limit the CPU time and the memory that `ru` reports for a real process.

`scripts/verify.sh` runs this module alone, because other checks that run at the same time can raise those numbers.
"""
from __future__ import annotations

import sys
import unittest

import test_byte_stack_perf as perf


class RuLimitTests(perf.RuCase):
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


if __name__ == "__main__":
    unittest.main()
