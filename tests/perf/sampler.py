#!/usr/bin/env python3
"""Hyperfine 1.19.0 + ru launcher sampling driver for byte-stack perf scans.

Splits each benchmark's samples into 4 rounds with a rotating benchmark order,
captures wall time via hyperfine -N --export-json and per-run rusage + /proc/self/io
via the C `ru` launcher on inherited fd 3, verifies exit code and normalized stdout
digests for the error gate, and keeps raw samples in the newest 3 run folders.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import statistics
import subprocess
import sys
from typing import Any, Iterator, Mapping, Sequence

import fingerprint as fp_mod
import fixtures as fix_mod


PERF_DIR = Path(__file__).resolve().parent
REPO_ROOT = PERF_DIR.parents[1]
DEFAULT_RU_BIN = PERF_DIR / "ru"
FIXTURES_SCRIPT = PERF_DIR / "fixtures.py"


class HarnessError(RuntimeError):
    """Raised on missing tooling, malformed launcher output, or fixture/harness failures."""


def resolve_ru_bin(ru_bin: Path | None = None) -> Path:
    if ru_bin is not None:
        return Path(ru_bin)
    env_ru = os.environ.get("BYTE_STACK_PERF_RU", "").strip()
    return Path(env_ru) if env_ru else DEFAULT_RU_BIN


def check_ru_binary(ru_bin: Path) -> Path:
    path = Path(ru_bin)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise HarnessError("missing or non-executable ru binary (compile tests/perf/ru.c first)")
    return path.resolve()


def check_hyperfine_version(hyperfine_bin: str, required_version: str) -> str:
    try:
        version = fp_mod.read_hyperfine_version(hyperfine_bin)
    except fp_mod.FingerprintError as exc:
        raise HarnessError(str(exc)) from exc
    if required_version and version != required_version:
        raise HarnessError(f"hyperfine version mismatch (expected {required_version})")
    return version


def parse_ru_lines(text: str) -> list[dict[str, int]]:
    """Parse fd-3 lines emitted by `ru`: utime_us stime_us maxrss_kb rchar wchar syscr exit."""
    rows: list[dict[str, int]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) != 7:
            raise HarnessError(f"malformed ru output on line {lineno}: expected 7 fields")
        try:
            utime_us, stime_us, maxrss_kb, rchar, wchar, syscr, exit_code = (int(p) for p in parts)
        except ValueError as exc:
            raise HarnessError(f"non-integer ru field on line {lineno}") from exc
        rows.append(
            {
                "utime_us": utime_us,
                "stime_us": stime_us,
                "maxrss_kb": maxrss_kb,
                "rchar": rchar,
                "wchar": wchar,
                "syscr": syscr,
                "exit": exit_code,
            }
        )
    return rows


def rotate_benchmarks(benchmarks: Sequence[Mapping[str, Any]], round_index: int, total_rounds: int) -> list[Mapping[str, Any]]:
    """Return a deterministic rotated benchmark order for `round_index`."""
    items = list(benchmarks)
    count = len(items)
    if count <= 1:
        return items
    step = max(1, count // max(1, total_rounds))
    offset = (round_index * step) % count
    return items[offset:] + items[:offset]


@contextmanager
def bind_fd3(log_path: Path) -> Iterator[None]:
    """Bind `log_path` to file descriptor 3 (inheritable) and restore prior fd 3 on exit."""
    saved_fd: int | None = None
    try:
        saved_fd = os.dup(3)
        os.set_inheritable(saved_fd, False)
    except OSError:
        saved_fd = None

    opened = -1
    fd3_bound = False
    try:
        opened = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND, 0o600)
        if opened == 3:
            opened = -1
            fd3_bound = True
        else:
            os.dup2(opened, 3)
            fd3_bound = True
            os.close(opened)
            opened = -1
        os.set_inheritable(3, True)
        yield
    finally:
        if opened >= 0:
            try:
                os.close(opened)
            except OSError:
                pass
        if saved_fd is not None:
            try:
                os.dup2(saved_fd, 3)
            finally:
                os.close(saved_fd)
        elif fd3_bound:
            try:
                os.close(3)
            except OSError:
                pass


def build_hyperfine_command(
    ru_bin: Path,
    bench_argv: Sequence[str],
    *,
    runs: int,
    warmup: int,
    export_json: Path,
    stdin_path: Path | None = None,
    prepare_cmd: str | None = None,
    hyperfine_bin: str = "hyperfine",
) -> list[str]:
    """Build the hyperfine 1.19.0 command using `-N`, `--input`, `--prepare`, and `ru`."""
    cmd = [
        hyperfine_bin,
        "-N",
        "--ignore-failure",
        "--warmup",
        str(warmup),
        "--runs",
        str(runs),
        "--export-json",
        str(export_json),
    ]
    if stdin_path is not None:
        cmd.extend(["--input", str(stdin_path)])
    if prepare_cmd is not None:
        cmd.extend(["--prepare", prepare_cmd])
    ru_cmd = " ".join(shlex.quote(arg) for arg in (str(ru_bin), *bench_argv))
    cmd.append(ru_cmd)
    return cmd


def _benchmark_env(fixture_info: Mapping[str, Any], plugin_src: Path, extra_env: Mapping[str, str]) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(fixture_info["home"]),
        "CLAUDE_CONFIG_DIR": str(fixture_info["claude_dir"]),
        "CODEX_HOME": str(Path(str(fixture_info["home"])) / ".codex"),
        "CLAUDE_PLUGIN_ROOT": str(plugin_src.resolve()),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    values = {**fixture_info, "path": env["PATH"]}
    for k, v in extra_env.items():
        env[str(k)] = str(v).format(**values)
    return env


def expand_benchmark(
    bench: Mapping[str, Any],
    fixture_info: Mapping[str, Any],
    plugin_src: Path,
) -> dict[str, Any]:
    # A target outside the plugin starts with {repo}. Its absolute path replaces plugin_src.
    script_path = plugin_src / str(bench["script"]).format(repo=REPO_ROOT)
    if not script_path.is_file():
        raise HarnessError(f"missing benchmark target script: {bench['script']}")
    interpreter = "sh" if script_path.suffix == ".sh" else sys.executable
    argv = [interpreter, str(script_path), *(str(a).format(**fixture_info) for a in bench.get("args", ()))]
    cwd = Path(str(bench["cwd"]).format(**fixture_info))
    stdin_raw = bench.get("stdin")
    stdin_path = Path(str(stdin_raw).format(**fixture_info)) if stdin_raw else None
    prepare_case = bench.get("prepare_case")
    prepare_cmd = (
        " ".join(
            shlex.quote(part)
            for part in (sys.executable, str(FIXTURES_SCRIPT), "reset", str(prepare_case), str(fixture_info["root"]))
        )
        if prepare_case
        else None
    )
    env = _benchmark_env(fixture_info, plugin_src, bench.get("env", {}))
    return {
        "id": str(bench["id"]),
        "group": str(bench["group"]),
        "runs": int(bench["runs"]),
        "warmup": int(bench.get("warmup", 2)),
        "expected_exit": int(bench.get("expected_exit", 0)),
        "prepare_case": str(prepare_case) if prepare_case else None,
        "prepare_cmd": prepare_cmd,
        "argv": argv,
        "cwd": cwd,
        "stdin_path": stdin_path,
        "env": env,
    }


def verify_benchmark_output(
    expanded: Mapping[str, Any],
    *,
    fixture_root: Path,
    plugin_src: Path,
    expected_entry: Mapping[str, Any] | None = None,
) -> tuple[bool, bool, int, str]:
    """Run one clean probe to check exit code and normalized stdout digest."""
    if expanded["prepare_case"]:
        fix_mod.reset_case(expanded["prepare_case"], fixture_root)
    stdin_bytes = expanded["stdin_path"].read_bytes() if expanded["stdin_path"] is not None else None
    try:
        res = subprocess.run(
            expanded["argv"],
            cwd=str(expanded["cwd"]),
            env=expanded["env"],
            input=stdin_bytes,
            capture_output=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HarnessError(f"benchmark probe failed for {expanded['id']}") from exc

    out_text = res.stdout.decode("utf-8", "replace")
    digest = fix_mod.stdout_digest(out_text, fixture_root=fixture_root, plugin_src=plugin_src)
    expected_exit = int(expanded["expected_exit"])
    digest_ok = expected_entry is not None and digest == str(expected_entry["stdout_sha256"])
    return (res.returncode == expected_exit), digest_ok, res.returncode, digest


def run_canary(
    ru_bin: Path,
    *,
    hyperfine_bin: str = "hyperfine",
    runs: int = 20,
    warmup: int = 3,
    work_dir: Path,
) -> dict[str, Any]:
    """Run a deterministic bare-Python CPU canary via hyperfine + ru."""
    work_dir.mkdir(parents=True, exist_ok=True)
    export_json = work_dir / "canary.hyperfine.json"
    ru_log = work_dir / "canary.ru.log"
    bench_argv = [sys.executable, "-S", "-c", "sum(range(50000))"]
    cmd = build_hyperfine_command(
        ru_bin,
        bench_argv,
        runs=runs,
        warmup=warmup,
        export_json=export_json,
        hyperfine_bin=hyperfine_bin,
    )
    with bind_fd3(ru_log):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, pass_fds=(3,), timeout=180)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HarnessError("canary hyperfine execution failed") from exc
    if proc.returncode != 0:
        raise HarnessError("canary hyperfine exited non-zero")
    data = json.loads(export_json.read_text(encoding="utf-8"))
    times = [float(t) for t in data["results"][0]["times"]]
    ru_rows = parse_ru_lines(ru_log.read_text(encoding="utf-8"))
    if len(times) != runs or len(ru_rows) != warmup + runs:
        raise HarnessError("canary sample count mismatch between hyperfine and ru")
    ordered = sorted(times)
    p95_idx = min(len(ordered) - 1, max(0, int(0.95 * (len(ordered) - 1))))
    return {
        "runs": runs,
        "median_s": float(statistics.median(ordered)),
        "p95_s": float(ordered[p95_idx]),
    }


def make_run_dir(runs_root: Path, label: str = "scan") -> Path:
    runs_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{os.getpid()}-{label}"
    candidate = runs_root / base
    suffix = 0
    while candidate.exists():
        suffix += 1
        candidate = runs_root / f"{base}-{suffix}"
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def prune_run_dirs(runs_root: Path, keep: int = 3) -> list[str]:
    """Keep only the newest `keep` run folders under `runs_root`."""
    if keep < 0 or not runs_root.is_dir():
        return []
    dirs = [p for p in runs_root.iterdir() if p.is_dir() and not p.is_symlink()]
    dirs.sort(key=lambda p: (p.stat().st_mtime, p.name))
    removed: list[str] = []
    if len(dirs) > keep:
        for old in dirs[: len(dirs) - keep]:
            shutil.rmtree(old, ignore_errors=True)
            removed.append(old.name)
    return removed


def sample_benchmarks(
    benchmarks: Sequence[Mapping[str, Any]],
    *,
    fixture_info: Mapping[str, Any],
    plugin_src: Path,
    expected_benchmarks: Mapping[str, Mapping[str, Any]],
    ru_bin: Path,
    run_dir: Path,
    rounds: int = 4,
    hyperfine_bin: str = "hyperfine",
) -> dict[str, dict[str, Any]]:
    """Sample all given benchmarks across `rounds` rotating rounds using hyperfine + ru."""
    if rounds < 1:
        raise HarnessError("rounds must be >= 1")
    fixture_root = Path(str(fixture_info["root"]))
    expanded_list = [expand_benchmark(b, fixture_info, plugin_src) for b in benchmarks]

    accum: dict[str, dict[str, Any]] = {}
    for exp in expanded_list:
        total_runs = exp["runs"]
        if total_runs % rounds != 0:
            raise HarnessError(f"benchmark {exp['id']} runs ({total_runs}) not divisible by rounds ({rounds})")
        probe_exit_ok, probe_digest_ok, probe_rc, probe_digest = verify_benchmark_output(
            exp,
            fixture_root=fixture_root,
            plugin_src=plugin_src,
            expected_entry=expected_benchmarks[exp["id"]],
        )
        accum[exp["id"]] = {
            "id": exp["id"],
            "group": exp["group"],
            "expected_exit": exp["expected_exit"],
            "probe_exit": probe_rc,
            "probe_exit_ok": probe_exit_ok,
            "probe_digest": probe_digest,
            "digest_ok": probe_digest_ok,
            "exit_ok": probe_exit_ok,
            "samples": {"L": [], "U": [], "M": [], "IO": []},
            "round_samples": {"L": [], "U": [], "M": [], "IO": []},
            "syscr": [],
            "exits": [],
        }

    raw_dir = run_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    for round_idx in range(rounds):
        ordered = rotate_benchmarks(expanded_list, round_idx, rounds)
        for exp in ordered:
            bid = exp["id"]
            runs_per_round = exp["runs"] // rounds
            warmup = exp["warmup"]
            export_json = raw_dir / f"r{round_idx}_{bid}.hyperfine.json"
            ru_log = raw_dir / f"r{round_idx}_{bid}.ru.log"
            cmd = build_hyperfine_command(
                ru_bin,
                exp["argv"],
                runs=runs_per_round,
                warmup=warmup,
                export_json=export_json,
                stdin_path=exp["stdin_path"],
                prepare_cmd=exp["prepare_cmd"],
                hyperfine_bin=hyperfine_bin,
            )
            with bind_fd3(ru_log):
                try:
                    proc = subprocess.run(
                        cmd,
                        cwd=str(exp["cwd"]),
                        env=exp["env"],
                        capture_output=True,
                        text=True,
                        pass_fds=(3,),
                        timeout=max(120, runs_per_round * 30),
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    raise HarnessError(f"hyperfine failed for {bid} in round {round_idx}") from exc
            if proc.returncode != 0:
                raise HarnessError(f"hyperfine exited {proc.returncode} for {bid} in round {round_idx}")

            hf_data = json.loads(export_json.read_text(encoding="utf-8"))
            times = [float(t) for t in hf_data["results"][0]["times"]]
            ru_rows = parse_ru_lines(ru_log.read_text(encoding="utf-8"))
            if len(times) != runs_per_round:
                raise HarnessError(f"hyperfine returned {len(times)} times for {bid}, expected {runs_per_round}")
            expected_ru_lines = warmup + runs_per_round
            if len(ru_rows) != expected_ru_lines:
                raise HarnessError(
                    f"ru recorded {len(ru_rows)} lines for {bid} in round {round_idx}, expected {expected_ru_lines}"
                )
            timed_rows = ru_rows[warmup:]
            u_round = [row["utime_us"] + row["stime_us"] for row in timed_rows]
            m_round = [row["maxrss_kb"] for row in timed_rows]
            io_round = [row["rchar"] + row["wchar"] for row in timed_rows]

            rec = accum[bid]
            rec["samples"]["L"].extend(times)
            rec["samples"]["U"].extend(u_round)
            rec["samples"]["M"].extend(m_round)
            rec["samples"]["IO"].extend(io_round)
            rec["round_samples"]["L"].append(times)
            rec["round_samples"]["U"].append(u_round)
            rec["round_samples"]["M"].append(m_round)
            rec["round_samples"]["IO"].append(io_round)
            for row in timed_rows:
                rec["syscr"].append(row["syscr"])
                rec["exits"].append(row["exit"])
                if row["exit"] != exp["expected_exit"]:
                    rec["exit_ok"] = False

    (run_dir / "samples.json").write_text(
        json.dumps(accum, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return accum
