#!/usr/bin/env python3
"""Host fingerprint for byte-stack performance scans.

Hashes CPU model, core count, CPU scaling governor, kernel major version,
Python version, hyperfine version, and rustc and cargo versions. Holds no hostname or username.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys


PERF_DIR = Path(__file__).resolve().parent


class FingerprintError(RuntimeError):
    """Raised when a required host fingerprint component cannot be read."""


def read_cpu_model(cpuinfo_path: Path = Path("/proc/cpuinfo")) -> str:
    """Return normalized CPU model name from /proc/cpuinfo (or platform fallback)."""
    try:
        text = cpuinfo_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip().lower() in ("model name", "hardware", "cpu model"):
            model = " ".join(value.strip().split())
            if model:
                return model
    fallback = " ".join((platform.processor() or platform.machine() or "unknown").split())
    return fallback or "unknown"


def read_core_count() -> int:
    """Return logical CPU core count."""
    count = os.cpu_count()
    if count is None or count < 1:
        raise FingerprintError("cannot determine CPU core count")
    return int(count)


def read_governor(cpufreq_root: Path = Path("/sys/devices/system/cpu")) -> str:
    """Return scaling governor(s) from sysfs, or 'unknown' when unavailable."""
    governors: set[str] = set()
    if cpufreq_root.is_dir():
        for gov_file in sorted(cpufreq_root.glob("cpu*/cpufreq/scaling_governor")):
            try:
                value = gov_file.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if value:
                governors.add(value)
    if not governors:
        return "unknown"
    return ",".join(sorted(governors))


def read_kernel_major(release: str | None = None) -> str:
    """Return the kernel major version number (e.g. '7' from '7.0.0-44-generic')."""
    rel = release if release is not None else platform.release()
    match = re.match(r"^\s*(\d+)", rel or "")
    if not match:
        return "unknown"
    return match.group(1)


def read_python_version() -> str:
    """Return the Python version string (e.g. '3.14.4')."""
    return platform.python_version()


def read_hyperfine_version(hyperfine_bin: str = "hyperfine") -> str:
    """Run `hyperfine --version` and return the version string."""
    try:
        result = subprocess.run(
            [hyperfine_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired as exc:
        raise FingerprintError("hyperfine --version timed out") from exc
    except OSError as exc:
        raise FingerprintError("hyperfine is not installed or not executable") from exc
    if result.returncode != 0:
        raise FingerprintError("hyperfine --version exited non-zero")
    match = re.search(r"hyperfine\s+([0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9._-]+)?)", result.stdout)
    if not match:
        raise FingerprintError("cannot parse hyperfine version")
    return match.group(1)


def read_rust_tool_version(tool: str) -> str:
    """Return the version of `rustc` or `cargo` (e.g. '1.89.0'), or 'missing' when it is not installed.

    The scan runs the compiled programs, so a host without Rust can still take part.
    """
    try:
        # rustup picks the toolchain from the current folder, so always ask from this one.
        result = subprocess.run([tool, "--version"], cwd=PERF_DIR, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return "missing"
    except subprocess.TimeoutExpired as exc:
        raise FingerprintError(f"{tool} --version timed out") from exc
    except OSError as exc:
        raise FingerprintError(f"{tool} is not executable") from exc
    if result.returncode != 0:
        raise FingerprintError(f"{tool} --version exited non-zero")
    match = re.match(rf"{re.escape(tool)}\s+([0-9]+(?:\.[0-9]+){{1,3}}(?:[-+][A-Za-z0-9._-]+)?)", result.stdout)
    if not match:
        raise FingerprintError(f"cannot parse {tool} version")
    return match.group(1)


def collect_facts(
    *,
    hyperfine_bin: str = "hyperfine",
    hyperfine_version: str | None = None,
    cpu_model: str | None = None,
    core_count: int | None = None,
    governor: str | None = None,
    kernel_major: str | None = None,
    python_version: str | None = None,
    rustc_version: str | None = None,
    cargo_version: str | None = None,
) -> dict[str, object]:
    """Collect the eight host facts used for the fingerprint.

    Never includes hostname, username, or paths.
    """
    return {
        "cpu_model": cpu_model if cpu_model is not None else read_cpu_model(),
        "core_count": core_count if core_count is not None else read_core_count(),
        "governor": governor if governor is not None else read_governor(),
        "kernel_major": kernel_major if kernel_major is not None else read_kernel_major(),
        "python_version": python_version if python_version is not None else read_python_version(),
        "hyperfine_version": (
            hyperfine_version if hyperfine_version is not None else read_hyperfine_version(hyperfine_bin)
        ),
        "rustc_version": rustc_version if rustc_version is not None else read_rust_tool_version("rustc"),
        "cargo_version": cargo_version if cargo_version is not None else read_rust_tool_version("cargo"),
    }


def compute_fingerprint(facts: dict[str, object]) -> str:
    """Return the lowercase hex SHA-256 of canonicalized fingerprint facts."""
    allowed_keys = (
        "cargo_version",
        "core_count",
        "cpu_model",
        "governor",
        "hyperfine_version",
        "kernel_major",
        "python_version",
        "rustc_version",
    )
    canonical = {k: facts[k] for k in allowed_keys}
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def host_fingerprint(
    *,
    hyperfine_bin: str = "hyperfine",
    hyperfine_version: str | None = None,
) -> tuple[str, dict[str, object]]:
    """Return `(sha256_hex, facts)` for the current host."""
    facts = collect_facts(hyperfine_bin=hyperfine_bin, hyperfine_version=hyperfine_version)
    return compute_fingerprint(facts), facts


def main() -> int:
    try:
        digest, facts = host_fingerprint()
    except FingerprintError as exc:
        print(f"fingerprint error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"fingerprint": digest, "facts": facts}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
