#!/usr/bin/env python3
"""CLI for byte-stack performance calibration, baseline init, and regression scans.

Commands:
  calibrate [--runs N] [--src DIR] [--state-dir DIR]
  init [--force] [--src DIR] [--state-dir DIR]
  run [--only SEL | --quick] [--no-update] [--src DIR] [--state-dir DIR] [--json]

Exit codes:
  0  pass (no regressions)
  1  regression (any category regressed or tripped its error gate; baseline untouched)
  2  harness, fixture, selector, schema, or environment error (baseline untouched)
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

PERF_DIR = Path(__file__).resolve().parent
if str(PERF_DIR) not in sys.path:
    sys.path.insert(0, str(PERF_DIR))

import baseline as base_mod
import fingerprint as fp_mod
import fixtures as fix_mod
import sampler as samp_mod
import scoring as score_mod


REPO_ROOT = PERF_DIR.parents[1]
DEFAULT_PLUGIN_SRC = REPO_ROOT / "plugins" / "byte-stack"
CONFIG_PATH = PERF_DIR / "config.json"
EXPECTED_PATH = PERF_DIR / "expected.json"


class EnvironmentErrorExit2(RuntimeError):
    """Raised for any environment, harness, schema, selector, or fixture error (exit 2)."""


class _FixedParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # Print fixed text per CODING_STANDARDS.md so user arguments are never echoed.
        print(f"{self.format_usage()}scan.py: error: invalid or missing arguments (run with --help)", file=sys.stderr)
        raise SystemExit(2)


def _load_config() -> tuple[dict[str, Any], str]:
    try:
        raw = CONFIG_PATH.read_bytes()
        cfg = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise EnvironmentErrorExit2("failed to read tests/perf/config.json") from exc
    return cfg, base_mod.file_sha256(CONFIG_PATH)


def _load_expected() -> dict[str, Any]:
    try:
        data = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EnvironmentErrorExit2("failed to read tests/perf/expected.json") from exc
    if not isinstance(data, dict) or "benchmarks" not in data or "fixture_digest" not in data:
        raise EnvironmentErrorExit2("invalid tests/perf/expected.json")
    return data


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run Git in repo, without the variables that Git sets for its own hooks. They would name another repository."""
    drop = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
    env = {name: value for name, value in os.environ.items() if name not in drop}
    return subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, timeout=10)


def _git_head_sha(repo: Path = REPO_ROOT) -> str:
    try:
        res = _git(repo, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvironmentErrorExit2("failed to determine git HEAD commit") from exc
    sha = res.stdout.strip().lower()
    if res.returncode != 0 or not base_mod.COMMIT_RE.fullmatch(sha):
        raise EnvironmentErrorExit2("cannot resolve 40-character git HEAD commit SHA")
    return sha


def _warn_stale_baseline(baseline_commit: str, commit: str, repo: Path = REPO_ROOT) -> None:
    """Warn on stderr when the baseline was measured at an older commit, or at one outside this history."""
    if baseline_commit == commit:
        return

    def git(*args: str) -> subprocess.CompletedProcess[str] | None:
        try:
            return _git(repo, *args)
        except (OSError, subprocess.SubprocessError):
            return None

    ancestor = git("merge-base", "--is-ancestor", baseline_commit, commit)
    count = git("rev-list", "--count", f"{baseline_commit}..{commit}")
    if ancestor is not None and ancestor.returncode == 0 and count is not None and count.returncode == 0:
        number = int(count.stdout)
        state = f"is {number} {'commit' if number == 1 else 'commits'} behind {commit[:12]}"
    else:
        state = f"is not in the history of {commit[:12]}"
    print(
        f"perf scan: warning: the baseline is stale: its commit {baseline_commit[:12]} {state}."
        " Run `scan.py init --force` to measure a new one.",
        file=sys.stderr,
    )


# The scan's own back-to-back runs keep one CPU busy, so the 1-minute load average can read above
# 1.0 right after a run even on an idle host. That average decays with a 60 s time constant. A 180 s
# wait is three time constants, so the average falls by a factor of about 20 in that time: an idle
# host settles even after a heavy burst, while a host that stays busy still fails.
LOAD_SETTLE_S = 180.0
LOAD_POLL_S = 5.0


def _check_load_average(max_load_avg: float) -> float:
    deadline = time.monotonic() + LOAD_SETTLE_S
    announced = False
    while True:
        try:
            load1 = float(os.getloadavg()[0])
        except (AttributeError, OSError) as exc:
            raise EnvironmentErrorExit2("cannot read host load average") from exc
        if load1 <= max_load_avg:
            return load1
        if time.monotonic() >= deadline:
            raise EnvironmentErrorExit2(
                f"unfit host: 1-minute load average {load1:.2f} exceeds limit {max_load_avg:.2f}"
                f" after waiting {LOAD_SETTLE_S:.0f} s"
            )
        if not announced:
            print(
                f"perf scan: waiting up to {LOAD_SETTLE_S:.0f} s for the 1-minute load average to drop to the limit",
                file=sys.stderr,
            )
            announced = True
        time.sleep(LOAD_POLL_S)


def _check_canary_drift(current_median: float, calibrated_median: float, max_drift: float) -> float:
    if calibrated_median <= 0.0:
        raise EnvironmentErrorExit2("invalid calibrated canary baseline")
    drift = abs(current_median - calibrated_median) / calibrated_median
    if drift > max_drift:
        raise EnvironmentErrorExit2(
            f"unfit host: canary drift {drift * 100:.1f}% exceeds limit {max_drift * 100:.1f}%"
        )
    return drift


def _benchmarks_by_group(cfg: Mapping[str, Any]) -> dict[str, list[str]]:
    by_group: dict[str, list[str]] = {g: [] for g in score_mod.GROUPS}
    for bench in cfg["benchmarks"]:
        by_group[str(bench["group"])].append(str(bench["id"]))
    return by_group


def _select_benchmarks(cfg: Mapping[str, Any], selected_categories: set[tuple[str, str]]) -> list[dict[str, Any]]:
    selected_groups = {g for g, _ in selected_categories}
    return [dict(b) for b in cfg["benchmarks"] if str(b["group"]) in selected_groups]


def _prepare_checked_fixtures(plugin_src: Path, expected: Mapping[str, Any], tmp_root: Path) -> dict[str, Any]:
    try:
        info = fix_mod.build_fixtures(tmp_root, plugin_src)
        digest = fix_mod.fixture_content_digest(tmp_root)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise EnvironmentErrorExit2("failed to build deterministic fixtures") from exc
    if digest != str(expected["fixture_digest"]):
        raise EnvironmentErrorExit2("fixture content digest mismatch against expected.json")
    return info


def _format_text_report(
    *,
    mode: str,
    commit: str,
    verdicts: Mapping[str, Mapping[str, Mapping[str, Any]]],
    composite: float | None,
    regressed: Sequence[str],
    raised: Sequence[str],
    baseline_written: bool,
) -> str:
    lines = [
        f"byte-stack perf {mode} (commit {commit[:12]})",
        f"{'CATEGORY':<18} {'STATUS':<14} {'POINT':>8} {'OPT':>8} {'PES':>8} {'MARK':>8} {'EPS':>6}",
        "-" * 74,
    ]
    for group in score_mod.GROUPS:
        for metric in score_mod.METRICS:
            cat_name = f"{group}.{metric}"
            entry = verdicts[group][metric]
            status = str(entry["status"])
            mark = float(entry["baseline"])
            eps = float(entry["epsilon"])
            if status == "not measured":
                lines.append(f"{cat_name:<18} {'not measured':<14} {'-':>8} {'-':>8} {'-':>8} {mark:>8.2f} {eps:>6.2f}")
            else:
                lines.append(
                    f"{cat_name:<18} {status:<14} "
                    f"{float(entry['point']):>8.2f} {float(entry['opt']):>8.2f} {float(entry['pes']):>8.2f} "
                    f"{mark:>8.2f} {eps:>6.2f}"
                )
    lines.append("-" * 74)
    comp_str = f"{composite:.2f}" if composite is not None else "n/a"
    lines.append(f"composite (informational): {comp_str}")
    lines.append(f"regressed ({len(regressed)}): {', '.join(regressed) if regressed else 'none'}")
    lines.append(f"raised ({len(raised)}): {', '.join(raised) if raised else 'none'}")
    lines.append(f"baseline updated: {'yes' if baseline_written else 'no'}")
    return "\n".join(lines)


def _cmd_calibrate(args: argparse.Namespace) -> int:
    cfg, cfg_sha = _load_config()
    runs = int(cfg["calibration_runs"]) if args.runs is None else int(args.runs)
    if runs < 2:
        raise EnvironmentErrorExit2("--runs must be at least 2")
    expected = _load_expected()
    plugin_src = Path(args.src).resolve()
    if not plugin_src.is_dir():
        raise EnvironmentErrorExit2("missing plugin source directory for --src")

    ru_bin = samp_mod.check_ru_binary(samp_mod.resolve_ru_bin(args.ru))
    samp_mod.check_hyperfine_version(args.hyperfine, str(cfg["required_hyperfine_version"]))
    fp_hash, fp_facts = fp_mod.host_fingerprint(hyperfine_bin=args.hyperfine)
    _check_load_average(float(cfg["max_load_avg"]))

    runs_root = base_mod.runs_dir(args.state_dir)
    calib_run_dir = samp_mod.make_run_dir(runs_root, label="calibrate")

    canary_cfg = cfg["canary"]
    canary_stats = samp_mod.run_canary(
        ru_bin,
        hyperfine_bin=args.hyperfine,
        runs=int(canary_cfg["runs"]),
        warmup=int(canary_cfg["warmup"]),
        work_dir=calib_run_dir / "canary",
    )

    all_categories = {(g, m) for g in score_mod.GROUPS for m in score_mod.METRICS}
    by_group = _benchmarks_by_group(cfg)
    selected_benches = _select_benchmarks(cfg, all_categories)

    run_samples: list[dict[str, dict[str, Any]]] = []
    with tempfile.TemporaryDirectory(prefix="bs-perf-calib-") as tmp:
        plugin_src = fix_mod.tracked_plugin(plugin_src, Path(tmp))
        fixture_info = _prepare_checked_fixtures(plugin_src, expected, Path(tmp) / "fixtures")
        for run_idx in range(runs):
            _check_load_average(float(cfg["max_load_avg"]))
            sub_dir = calib_run_dir / f"aa_{run_idx:02d}"
            sub_dir.mkdir(parents=True, exist_ok=True)
            samples = samp_mod.sample_benchmarks(
                selected_benches,
                fixture_info=fixture_info,
                plugin_src=plugin_src,
                expected_benchmarks=expected["benchmarks"],
                ru_bin=ru_bin,
                run_dir=sub_dir,
                rounds=int(cfg["rounds"]),
                hyperfine_bin=args.hyperfine,
            )
            for bid, rec in samples.items():
                if not rec["exit_ok"] or not rec["digest_ok"]:
                    raise EnvironmentErrorExit2(f"calibration error gate tripped on benchmark {bid}")
            run_samples.append(samples)

    # Pool samples across all calibration runs to compute frozen anchors g and k.
    anchors: dict[str, dict[str, dict[str, float]]] = {}
    for bench in selected_benches:
        bid = str(bench["id"])
        anchors[bid] = {}
        for metric in score_mod.METRICS:
            per_run_rounds = [
                rs.get(metric, ()) if isinstance(rs, Mapping) else ()
                for samples in run_samples
                for rs in (samples[bid].get("round_samples"),)
            ]
            if per_run_rounds and all(per_run_rounds):
                pooled_rounds = [list(rv) for run_r in per_run_rounds for rv in run_r]
                anchors[bid][metric] = score_mod.anchors_from_rounds(pooled_rounds, metric)
            else:
                pooled = [float(v) for samples in run_samples for v in samples[bid]["samples"][metric]]
                anchors[bid][metric] = score_mod.anchors_from_samples(pooled, metric)

    # Score every calibration A/A run against frozen anchors.
    run_categories: list[dict[str, dict[str, dict[str, Any]]]] = []
    for samples in run_samples:
        cats, _ = score_mod.score_categories(by_group, samples, anchors, all_categories)
        run_categories.append(cats)

    epsilons: dict[str, dict[str, float]] = {g: {} for g in score_mod.GROUPS}
    for group in score_mod.GROUPS:
        for metric in score_mod.METRICS:
            points = [float(cats[group][metric]["point"]) for cats in run_categories]
            epsilons[group][metric] = score_mod.compute_epsilon(
                points,
                min_epsilon=float(cfg["min_epsilon"]),
                iqr_multiplier=float(cfg["iqr_multiplier"]),
            )

    pair_failures = score_mod.calibration_pair_check(run_categories, epsilons)
    if pair_failures:
        failing_cats = sorted({str(item["category"]) for item in pair_failures})
        raise EnvironmentErrorExit2(
            f"calibration pair check failed (fence too tight on {', '.join(failing_cats)}; "
            f"{len(pair_failures)} pair violation(s))"
        )

    calibration_payload = {
        "schema_version": base_mod.SCHEMA_VERSION,
        "created_at": base_mod.utc_now_iso(),
        "runs": runs,
        "fingerprint": fp_hash,
        "fingerprint_facts": fp_facts,
        "config_sha256": cfg_sha,
        "canary": canary_stats,
        "anchors": anchors,
        "epsilons": epsilons,
    }
    samp_mod.prune_run_dirs(runs_root, keep=int(cfg["keep_run_dirs"]))
    calib_file = base_mod.calibration_path(args.state_dir)
    base_mod.save_calibration(calib_file, calibration_payload)

    print(f"Calibration complete ({runs} A/A runs, pair check passed).")
    print("Calibration written to calibration.json.")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    base_file = base_mod.baseline_path(args.state_dir)
    if base_file.exists() and not args.force:
        raise EnvironmentErrorExit2("baseline.json already exists (pass --force to overwrite)")

    cfg, cfg_sha = _load_config()
    expected = _load_expected()
    plugin_src = Path(args.src).resolve()
    if not plugin_src.is_dir():
        raise EnvironmentErrorExit2("missing plugin source directory for --src")

    ru_bin = samp_mod.check_ru_binary(samp_mod.resolve_ru_bin(args.ru))
    samp_mod.check_hyperfine_version(args.hyperfine, str(cfg["required_hyperfine_version"]))
    fp_hash, _ = fp_mod.host_fingerprint(hyperfine_bin=args.hyperfine)

    calib_file = base_mod.calibration_path(args.state_dir)
    if not calib_file.is_file():
        raise EnvironmentErrorExit2("missing calibration.json (run `scan.py calibrate --runs 8` first)")
    try:
        calib = base_mod.load_calibration(calib_file)
        calib_sha = base_mod.file_sha256(calib_file)
    except (OSError, ValueError) as exc:
        raise EnvironmentErrorExit2("failed to load calibration.json") from exc

    if calib["fingerprint"] != fp_hash:
        raise EnvironmentErrorExit2("host fingerprint mismatch against calibration.json")
    if calib["config_sha256"] != cfg_sha:
        raise EnvironmentErrorExit2("config hash mismatch against calibration.json")

    commit = args.commit.lower() if args.commit else _git_head_sha()
    if not base_mod.COMMIT_RE.fullmatch(commit):
        raise EnvironmentErrorExit2("invalid --commit SHA (expected 40 lowercase hex characters)")
    _check_load_average(float(cfg["max_load_avg"]))

    runs_root = base_mod.runs_dir(args.state_dir)
    run_dir = samp_mod.make_run_dir(runs_root, label="init")
    canary_cfg = cfg["canary"]
    canary_now = samp_mod.run_canary(
        ru_bin,
        hyperfine_bin=args.hyperfine,
        runs=int(canary_cfg["runs"]),
        warmup=int(canary_cfg["warmup"]),
        work_dir=run_dir / "canary",
    )
    _check_canary_drift(
        float(canary_now["median_s"]),
        float(calib["canary"]["median_s"]),
        float(cfg["max_canary_drift"]),
    )

    all_categories = {(g, m) for g in score_mod.GROUPS for m in score_mod.METRICS}
    by_group = _benchmarks_by_group(cfg)
    selected_benches = _select_benchmarks(cfg, all_categories)

    with tempfile.TemporaryDirectory(prefix="bs-perf-init-") as tmp:
        plugin_src = fix_mod.tracked_plugin(plugin_src, Path(tmp))
        fixture_info = _prepare_checked_fixtures(plugin_src, expected, Path(tmp) / "fixtures")
        samples = samp_mod.sample_benchmarks(
            selected_benches,
            fixture_info=fixture_info,
            plugin_src=plugin_src,
            expected_benchmarks=expected["benchmarks"],
            ru_bin=ru_bin,
            run_dir=run_dir,
            rounds=int(cfg["rounds"]),
            hyperfine_bin=args.hyperfine,
        )

    categories, _ = score_mod.score_categories(by_group, samples, calib["anchors"], all_categories)
    for group in score_mod.GROUPS:
        for metric in score_mod.METRICS:
            if categories[group][metric]["error_gate"]:
                raise EnvironmentErrorExit2(f"init error gate tripped on {group}.{metric}")

    scores = {
        group: {metric: float(categories[group][metric]["point"]) for metric in score_mod.METRICS}
        for group in score_mod.GROUPS
    }
    record = base_mod.build_baseline_record(
        commit=commit,
        fingerprint=fp_hash,
        config_sha256=cfg_sha,
        calibration_sha256=calib_sha,
        scores=scores,
    )
    samp_mod.prune_run_dirs(runs_root, keep=int(cfg["keep_run_dirs"]))
    base_mod.save_baseline(base_file, record)

    composite = score_mod.compute_composite(
        categories,
        group_weights=cfg["group_weights"],
        metric_weights=cfg["metric_weights"],
    )
    print(f"Baseline initialized in baseline.json (commit {commit[:12]}, composite {composite:.2f}).")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    # Validate selectors first so unknown selectors exit 2 immediately.
    try:
        selected_categories = score_mod.parse_selectors(args.only, quick=args.quick)
    except score_mod.SelectorError as exc:
        raise EnvironmentErrorExit2(str(exc)) from exc

    cfg, cfg_sha = _load_config()
    expected = _load_expected()
    plugin_src = Path(args.src).resolve()
    if not plugin_src.is_dir():
        raise EnvironmentErrorExit2("missing plugin source directory for --src")

    ru_bin = samp_mod.check_ru_binary(samp_mod.resolve_ru_bin(args.ru))

    calib_file = base_mod.calibration_path(args.state_dir)
    base_file = base_mod.baseline_path(args.state_dir)
    if not calib_file.is_file():
        raise EnvironmentErrorExit2("missing calibration.json")
    if not base_file.is_file():
        raise EnvironmentErrorExit2("missing baseline.json")

    try:
        calib = base_mod.load_calibration(calib_file)
        calib_sha = base_mod.file_sha256(calib_file)
    except (OSError, ValueError) as exc:
        raise EnvironmentErrorExit2("failed to load calibration.json") from exc

    try:
        current_baseline = base_mod.load_baseline(base_file)
    except (OSError, ValueError, base_mod.BaselineValidationError) as exc:
        raise EnvironmentErrorExit2("invalid baseline.json") from exc

    samp_mod.check_hyperfine_version(args.hyperfine, str(cfg["required_hyperfine_version"]))
    fp_hash, _ = fp_mod.host_fingerprint(hyperfine_bin=args.hyperfine)

    if calib["fingerprint"] != fp_hash or current_baseline["fingerprint"] != fp_hash:
        raise EnvironmentErrorExit2("host fingerprint mismatch")
    if calib["config_sha256"] != cfg_sha or current_baseline["config_sha256"] != cfg_sha:
        raise EnvironmentErrorExit2("config hash mismatch")
    if current_baseline["calibration_sha256"] != calib_sha:
        raise EnvironmentErrorExit2("calibration hash mismatch")

    commit = args.commit.lower() if args.commit else _git_head_sha()
    if not base_mod.COMMIT_RE.fullmatch(commit):
        raise EnvironmentErrorExit2("invalid --commit SHA (expected 40 lowercase hex characters)")
    _warn_stale_baseline(str(current_baseline["commit"]), commit)
    _check_load_average(float(cfg["max_load_avg"]))

    runs_root = base_mod.runs_dir(args.state_dir)
    run_dir = samp_mod.make_run_dir(runs_root, label="run")
    canary_cfg = cfg["canary"]
    canary_now = samp_mod.run_canary(
        ru_bin,
        hyperfine_bin=args.hyperfine,
        runs=int(canary_cfg["runs"]),
        warmup=int(canary_cfg["warmup"]),
        work_dir=run_dir / "canary",
    )
    _check_canary_drift(
        float(canary_now["median_s"]),
        float(calib["canary"]["median_s"]),
        float(cfg["max_canary_drift"]),
    )

    by_group = _benchmarks_by_group(cfg)
    selected_benches = _select_benchmarks(cfg, selected_categories)

    with tempfile.TemporaryDirectory(prefix="bs-perf-run-") as tmp:
        plugin_src = fix_mod.tracked_plugin(plugin_src, Path(tmp))
        fixture_info = _prepare_checked_fixtures(plugin_src, expected, Path(tmp) / "fixtures")
        samples = samp_mod.sample_benchmarks(
            selected_benches,
            fixture_info=fixture_info,
            plugin_src=plugin_src,
            expected_benchmarks=expected["benchmarks"],
            ru_bin=ru_bin,
            run_dir=run_dir,
            rounds=int(cfg["rounds"]),
            hyperfine_bin=args.hyperfine,
        )

    categories, _ = score_mod.score_categories(by_group, samples, calib["anchors"], selected_categories)
    composite = score_mod.compute_composite(
        categories,
        group_weights=cfg["group_weights"],
        metric_weights=cfg["metric_weights"],
    )
    policy = score_mod.evaluate_policy(
        categories,
        current_baseline["scores"],
        calib["epsilons"],
        selected_categories,
    )

    should_write_baseline = bool(policy["exit_code"] == 0 and policy["changed"] and not args.no_update)
    updated_record: dict[str, Any] | None = None
    if should_write_baseline:
        updated_record = base_mod.build_baseline_record(
            commit=commit,
            fingerprint=fp_hash,
            config_sha256=cfg_sha,
            calibration_sha256=calib_sha,
            scores=policy["updated_scores"],
            created_at=current_baseline["created_at"],
            updated_at=base_mod.utc_now_iso(),
        )

    summary_payload = {
        "commit": commit,
        "exit_code": policy["exit_code"],
        "composite": composite,
        "regressed": policy["regressed"],
        "raised": policy["raised"],
        "baseline_written": should_write_baseline,
        "verdicts": policy["verdicts"],
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    samp_mod.prune_run_dirs(runs_root, keep=int(cfg["keep_run_dirs"]))

    baseline_written = False
    if updated_record is not None:
        base_mod.save_baseline(base_file, updated_record)
        baseline_written = True

    if args.json:
        print(json.dumps(summary_payload, indent=2, sort_keys=True))
    else:
        print(
            _format_text_report(
                mode="run",
                commit=commit,
                verdicts=policy["verdicts"],
                composite=composite,
                regressed=policy["regressed"],
                raised=policy["raised"],
                baseline_written=baseline_written,
            )
        )
    return int(policy["exit_code"])


def build_parser() -> argparse.ArgumentParser:
    common = _FixedParser(add_help=False)
    common.add_argument(
        "--src",
        type=Path,
        default=DEFAULT_PLUGIN_SRC,
        help=(
            "Path to plugins/byte-stack. If Git tracks files here, the scan skips untracked and ignored files. "
            "Run git add on new files to include them."
        ),
    )
    common.add_argument("--state-dir", type=Path, default=None, help="Override state directory (default: $XDG_STATE_HOME/byte-stack-perf)")
    common.add_argument("--ru", type=Path, default=None, help="Path to compiled ru binary (default: tests/perf/ru)")
    common.add_argument("--hyperfine", default="hyperfine", help="Path or name of hyperfine executable")

    parser = _FixedParser(prog="scan.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    cal = sub.add_parser("calibrate", parents=[common], help="Run A/A calibration scans and save calibration.json")
    cal.add_argument(
        "--runs",
        type=int,
        default=None,
        help="Number of A/A calibration scans (default: calibration_runs in config.json)",
    )

    ini = sub.add_parser("init", parents=[common], help="Measure all 32 categories and write initial baseline.json")
    ini.add_argument("--commit", default=None, help="40-character commit SHA (default: git HEAD)")
    ini.add_argument("--force", action="store_true", help="Overwrite an existing baseline.json")

    run = sub.add_parser("run", parents=[common], help="Run performance scan and judge against baseline.json")
    run.add_argument("--only", default=None, help="Comma-separated GROUP or GROUP.METRIC selectors")
    run.add_argument("--quick", action="store_true", help="Measure every group except SUITE")
    run.add_argument("--no-update", action="store_true", help="Do not update baseline.json when marks improve")
    run.add_argument("--commit", default=None, help="40-character commit SHA (default: git HEAD)")
    run.add_argument("--json", action="store_true", help="Emit JSON report")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "calibrate":
            return _cmd_calibrate(args)
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "run":
            return _cmd_run(args)
        return 2
    except (
        EnvironmentErrorExit2,
        fix_mod.FixtureError,
        samp_mod.HarnessError,
        fp_mod.FingerprintError,
        base_mod.BaselineValidationError,
    ) as exc:
        print(f"perf scan error: {exc}", file=sys.stderr)
        return 2
    except Exception:
        print("perf scan error: internal harness failure", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
