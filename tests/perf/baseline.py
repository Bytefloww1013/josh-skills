#!/usr/bin/env python3
"""Baseline and calibration storage with schema validation and atomic writes.

Stores local host-specific files under `$XDG_STATE_HOME/byte-stack-perf/`
(default `~/.local/state/byte-stack-perf/`):
- `baseline.json`: one high-water mark per category, no history, validated against
  `tests/perf/baseline.schema.json`.
- `calibration.json`: frozen anchors, per-category epsilons, canary stats, host fingerprint.
- `runs/`: raw sample folders (newest 3 kept).
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping

from scoring import GROUPS, METRICS


SCHEMA_VERSION = 1
SCHEMA_PATH = Path(__file__).resolve().parent / "baseline.schema.json"
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UTC_TS_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")

REQUIRED_TOP_KEYS = frozenset({
    "schema_version",
    "commit",
    "created_at",
    "updated_at",
    "fingerprint",
    "config_sha256",
    "calibration_sha256",
    "scores",
})


class BaselineValidationError(ValueError):
    """Raised when a baseline record fails schema validation."""


def state_dir(override: Path | None = None) -> Path:
    """Return `$XDG_STATE_HOME/byte-stack-perf` (default `~/.local/state/byte-stack-perf`)."""
    if override is not None:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "byte-stack-perf"


def baseline_path(override_dir: Path | None = None) -> Path:
    return state_dir(override_dir) / "baseline.json"


def calibration_path(override_dir: Path | None = None) -> Path:
    return state_dir(override_dir) / "calibration.json"


def runs_dir(override_dir: Path | None = None) -> Path:
    return state_dir(override_dir) / "runs"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def validate_baseline_record(record: Any) -> list[str]:
    """Strictly validate a baseline record against baseline.schema.json (stdlib only)."""
    if not isinstance(record, dict):
        return ["baseline must be a JSON object"]

    errors: list[str] = []
    keys = set(record.keys())
    extra = sorted(keys - REQUIRED_TOP_KEYS)
    missing = sorted(REQUIRED_TOP_KEYS - keys)
    if extra:
        errors.append(f"unexpected top-level field(s): {', '.join(extra)}")
    if missing:
        errors.append(f"missing top-level field(s): {', '.join(missing)}")

    sv = record.get("schema_version")
    if "schema_version" in record:
        if isinstance(sv, bool) or not isinstance(sv, int) or sv != SCHEMA_VERSION:
            errors.append(f"schema_version must be integer {SCHEMA_VERSION}")

    commit = record.get("commit")
    if "commit" in record:
        if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
            errors.append("commit must be a 40-character lowercase hex SHA")

    for ts_field in ("created_at", "updated_at"):
        if ts_field in record:
            val = record[ts_field]
            if not isinstance(val, str) or not UTC_TS_RE.fullmatch(val):
                errors.append(f"{ts_field} must be a UTC ISO-8601 timestamp (YYYY-MM-DDTHH:MM:SSZ)")

    for hash_field in ("fingerprint", "config_sha256", "calibration_sha256"):
        if hash_field in record:
            val = record[hash_field]
            if not isinstance(val, str) or not SHA256_RE.fullmatch(val):
                errors.append(f"{hash_field} must be a 64-character lowercase hex SHA-256")

    scores = record.get("scores")
    if "scores" in record:
        if not isinstance(scores, dict):
            errors.append("scores must be an object")
        else:
            expected_groups = set(GROUPS)
            actual_groups = set(scores.keys())
            extra_groups = sorted(actual_groups - expected_groups)
            missing_groups = sorted(expected_groups - actual_groups)
            if extra_groups:
                errors.append(f"unexpected score group(s): {', '.join(extra_groups)}")
            if missing_groups:
                errors.append(f"missing score group(s): {', '.join(missing_groups)}")
            expected_metrics = set(METRICS)
            for group in GROUPS:
                if group not in scores:
                    continue
                gval = scores[group]
                if not isinstance(gval, dict):
                    errors.append(f"scores.{group} must be an object")
                    continue
                actual_metrics = set(gval.keys())
                extra_m = sorted(actual_metrics - expected_metrics)
                missing_m = sorted(expected_metrics - actual_metrics)
                if extra_m:
                    errors.append(f"scores.{group} has unexpected metric(s): {', '.join(extra_m)}")
                if missing_m:
                    errors.append(f"scores.{group} is missing metric(s): {', '.join(missing_m)}")
                for metric in METRICS:
                    if metric not in gval:
                        continue
                    sval = gval[metric]
                    if not _is_finite_number(sval):
                        errors.append(f"scores.{group}.{metric} must be a finite number")
                    elif float(sval) < 0.0 or float(sval) > 100.0:
                        errors.append(f"scores.{group}.{metric} must be between 0 and 100")

    return errors


def validate_baseline_jsonschema(record: Any, schema_path: Path = SCHEMA_PATH) -> list[str]:
    """Validate against Draft 2020-12 JSON Schema when `jsonschema` is installed, else stdlib validator."""
    errors = validate_baseline_record(record)
    try:
        import jsonschema  # type: ignore
    except ImportError:
        return errors
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    js_errors = [err.message for err in sorted(validator.iter_errors(record), key=str)]
    return errors or js_errors


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON using temp file + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def build_baseline_record(
    *,
    commit: str,
    fingerprint: str,
    config_sha256: str,
    calibration_sha256: str,
    scores: Mapping[str, Mapping[str, float]],
    created_at: str | None = None,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """Build and validate a baseline record matching baseline.schema.json."""
    now = utc_now_iso()
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "commit": commit,
        "created_at": created_at or now,
        "updated_at": updated_at or now,
        "fingerprint": fingerprint,
        "config_sha256": config_sha256,
        "calibration_sha256": calibration_sha256,
        "scores": {
            group: {metric: float(scores[group][metric]) for metric in METRICS}
            for group in GROUPS
        },
    }
    errors = validate_baseline_record(record)
    if errors:
        raise BaselineValidationError("; ".join(errors))
    return record


def load_baseline(path: Path) -> dict[str, Any]:
    """Read and validate a baseline JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    errors = validate_baseline_record(data)
    if errors:
        raise BaselineValidationError("; ".join(errors))
    return data


def save_baseline(path: Path, record: Mapping[str, Any]) -> None:
    """Validate and atomically save a baseline JSON file."""
    errors = validate_baseline_record(record)
    if errors:
        raise BaselineValidationError("; ".join(errors))
    atomic_write_json(path, record)


def load_calibration(path: Path) -> dict[str, Any]:
    """Read and sanity-check calibration.json."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("calibration.json must be a JSON object")
    for req in ("schema_version", "fingerprint", "config_sha256", "anchors", "epsilons", "canary"):
        if req not in data:
            raise ValueError(f"calibration.json missing field: {req}")
    if data["schema_version"] != SCHEMA_VERSION:
        raise ValueError("calibration.json schema_version mismatch")
    return data


def save_calibration(path: Path, calibration: Mapping[str, Any]) -> None:
    """Atomically save calibration.json."""
    atomic_write_json(path, calibration)
