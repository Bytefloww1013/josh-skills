#!/usr/bin/env bash
# External verification V1-V6 for the byte-stack performance scan.
#
# Usage:
#   bash tests/perf/verify_scan.sh [--offline]
#
# Full mode runs V1-V6 using an existing calibration.json in
# ${XDG_STATE_HOME:-$HOME/.local/state}/byte-stack-perf/ (copied into an
# isolated temporary state directory so your real baseline is never touched).
# --offline runs the checks that do not require hyperfine (ru build + V3 + V4 +
# V6 unknown selector).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PLUGIN_SRC="${REPO_ROOT}/plugins/byte-stack"
SCAN_PY="${SCRIPT_DIR}/scan.py"
RU_C="${SCRIPT_DIR}/ru.c"
RU_BIN="${SCRIPT_DIR}/ru"
OFFLINE=0

if [[ "${1:-}" == "--offline" ]]; then
    OFFLINE=1
elif [[ -n "${1:-}" ]]; then
    echo "usage: verify_scan.sh [--offline]" >&2
    exit 2
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/byte-stack-perf-verify.XXXXXX")"
cleanup() {
    rm -rf "${WORK}"
}
trap cleanup EXIT

sha256_file() {
    python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$1"
}

echo "==> Compiling ru.c"
gcc -O2 -Wall -Wextra -Werror -o "${RU_BIN}" "${RU_C}"

echo "==> V4: baseline schema accepts valid record and rejects all 7 bad records"
python3 - "${SCRIPT_DIR}" <<'PY'
import copy, json, pathlib, sys
perf_dir = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(perf_dir))
import baseline, scoring

valid = baseline.build_baseline_record(
    commit="a" * 40,
    fingerprint="b" * 64,
    config_sha256="c" * 64,
    calibration_sha256="d" * 64,
    scores={g: {m: 75.0 for m in scoring.METRICS} for g in scoring.GROUPS},
)
errs = baseline.validate_baseline_jsonschema(valid)
assert not errs, f"valid baseline rejected: {errs}"

cases = []
# 1. history array
r1 = copy.deepcopy(valid); r1["history"] = []; cases.append(("history array", r1))
# 2. score of 100.5
r2 = copy.deepcopy(valid); r2["scores"]["INIT"]["L"] = 100.5; cases.append(("score 100.5", r2))
# 3. no SUITE
r3 = copy.deepcopy(valid); del r3["scores"]["SUITE"]; cases.append(("no SUITE", r3))
# 4. SUITE with no IO
r4 = copy.deepcopy(valid); del r4["scores"]["SUITE"]["IO"]; cases.append(("SUITE without IO", r4))
# 5. extra group
r5 = copy.deepcopy(valid); r5["scores"]["EXTRA"] = {"L": 50.0, "U": 50.0, "M": 50.0, "IO": 50.0}; cases.append(("extra group", r5))
# 6. short commit
r6 = copy.deepcopy(valid); r6["commit"] = "d087513"; cases.append(("short commit", r6))
# 7. schema_version: 2
r7 = copy.deepcopy(valid); r7["schema_version"] = 2; cases.append(("schema_version 2", r7))

for label, bad in cases:
    std_errs = baseline.validate_baseline_record(bad)
    js_errs = baseline.validate_baseline_jsonschema(bad)
    assert std_errs, f"stdlib validator failed to reject: {label}"
    assert js_errs, f"jsonschema validator failed to reject: {label}"
    try:
        import jsonschema
    except ImportError:
        jsonschema = None
    if jsonschema is not None:
        schema = json.loads((perf_dir / "baseline.schema.json").read_text(encoding="utf-8"))
        direct_errs = list(jsonschema.Draft202012Validator(schema).iter_errors(bad))
        assert direct_errs, f"Draft202012Validator directly failed to reject: {label}"
    print(f"  PASS V4 rejected: {label}")
PY

echo "==> V3 (offline checks) & V6 unknown selector"
V3_STATE="${WORK}/v3-state"
mkdir -p "${V3_STATE}"
python3 - "${SCRIPT_DIR}" "${V3_STATE}" <<'PY'
import json, pathlib, sys
perf_dir = pathlib.Path(sys.argv[1])
st = pathlib.Path(sys.argv[2])
sys.path.insert(0, str(perf_dir))
import baseline, scoring

cfg_sha = baseline.file_sha256(perf_dir / "config.json")
calib = {
    "schema_version": 1,
    "created_at": "2026-01-01T00:00:00Z",
    "runs": 8,
    "fingerprint": "0" * 64,
    "config_sha256": cfg_sha,
    "canary": {"runs": 20, "median_s": 0.02, "p95_s": 0.03},
    "anchors": {},
    "epsilons": {g: {m: 2.0 for m in scoring.METRICS} for g in scoring.GROUPS},
}
calib_file = st / "calibration.json"
baseline.save_calibration(calib_file, calib)
calib_sha = baseline.file_sha256(calib_file)
rec = baseline.build_baseline_record(
    commit="a" * 40,
    fingerprint="0" * 64,
    config_sha256=cfg_sha,
    calibration_sha256=calib_sha,
    scores={g: {m: 70.0 for m in scoring.METRICS} for g in scoring.GROUPS},
)
baseline.save_baseline(st / "baseline.json", rec)
PY

V3_HASH_BEFORE="$(sha256_file "${V3_STATE}/baseline.json")"

set +e
python3 "${SCAN_PY}" run --state-dir "${V3_STATE}" --ru "${WORK}/missing-ru" --only INIT >/dev/null 2>&1
RC_MISSING_RU=$?
python3 "${SCAN_PY}" run --state-dir "${V3_STATE}" --ru "${RU_BIN}" --only NOPE >/dev/null 2>&1
RC_NOPE=$?
set -e

if [[ "${RC_MISSING_RU}" -ne 2 ]]; then
    echo "FAIL V3: missing ru exited ${RC_MISSING_RU} (expected 2)" >&2
    exit 1
fi
if [[ "${RC_NOPE}" -ne 2 ]]; then
    echo "FAIL V6: --only NOPE exited ${RC_NOPE} (expected 2)" >&2
    exit 1
fi
V3_HASH_AFTER="$(sha256_file "${V3_STATE}/baseline.json")"
if [[ "${V3_HASH_BEFORE}" != "${V3_HASH_AFTER}" ]]; then
    echo "FAIL V3: baseline changed after error exit" >&2
    exit 1
fi
echo "  PASS V3 missing ru -> exit 2, baseline unchanged"
echo "  PASS V6 --only NOPE -> exit 2, baseline unchanged"

if [[ "${OFFLINE}" -eq 1 ]]; then
    echo "Offline checks passed. Run without --offline on a calibrated host with hyperfine 1.19.0 for live V1-V6."
    exit 0
fi

if ! command -v hyperfine >/dev/null 2>&1; then
    echo "hyperfine is not on PATH; cannot run live V1, V2, V3(fingerprint), V5, V6." >&2
    exit 2
fi

HOST_STATE="${XDG_STATE_HOME:-${HOME}/.local/state}/byte-stack-perf"
if [[ ! -f "${HOST_STATE}/calibration.json" ]]; then
    echo "Missing calibration.json in state directory; run 'python3 tests/perf/scan.py calibrate --runs 8' first." >&2
    exit 2
fi

LIVE_STATE="${WORK}/live-state"
mkdir -p "${LIVE_STATE}"
cp "${HOST_STATE}/calibration.json" "${LIVE_STATE}/calibration.json"

echo "==> V1: repeatability (init + two scans on same commit)"
python3 "${SCAN_PY}" init --state-dir "${LIVE_STATE}" --ru "${RU_BIN}"
H0="$(sha256_file "${LIVE_STATE}/baseline.json")"
python3 "${SCAN_PY}" run --state-dir "${LIVE_STATE}" --ru "${RU_BIN}"
H1="$(sha256_file "${LIVE_STATE}/baseline.json")"
python3 "${SCAN_PY}" run --state-dir "${LIVE_STATE}" --ru "${RU_BIN}"
H2="$(sha256_file "${LIVE_STATE}/baseline.json")"
if [[ "${H0}" != "${H1}" || "${H0}" != "${H2}" ]]; then
    echo "FAIL V1: baseline hash changed across repeatability scans" >&2
    exit 1
fi
echo "  PASS V1 repeatability"

echo "==> V3 (live fingerprint mismatch)"
FP_STATE="${WORK}/fp-state"
cp -r "${LIVE_STATE}" "${FP_STATE}"
python3 - "${FP_STATE}/baseline.json" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
d = json.loads(p.read_text())
d["fingerprint"] = ("f" if d["fingerprint"][0] != "f" else "0") + d["fingerprint"][1:]
p.write_text(json.dumps(d, indent=2, sort_keys=True) + "\n")
PY
FP_HASH_BEFORE="$(sha256_file "${FP_STATE}/baseline.json")"
set +e
python3 "${SCAN_PY}" run --state-dir "${FP_STATE}" --ru "${RU_BIN}" --only INIT >/dev/null 2>&1
RC_FP=$?
set -e
FP_HASH_AFTER="$(sha256_file "${FP_STATE}/baseline.json")"
if [[ "${RC_FP}" -ne 2 || "${FP_HASH_BEFORE}" != "${FP_HASH_AFTER}" ]]; then
    echo "FAIL V3: fingerprint mismatch exited ${RC_FP} or modified baseline" >&2
    exit 1
fi
echo "  PASS V3 fingerprint mismatch"

echo "==> Preparing scratch copy whose launch.sh sleeps 50 ms before init"
DELAYED_SRC="${WORK}/delayed-byte-stack"
python3 - "${SCRIPT_DIR}" "${PLUGIN_SRC}" "${DELAYED_SRC}" <<'PY'
import pathlib, shutil, sys
perf_dir, src, dest = map(pathlib.Path, sys.argv[1:])
sys.path.insert(0, str(perf_dir))
import fixtures

try:
    staged = fixtures.tracked_plugin(src, dest.parent)
except fixtures.FixtureError as exc:
    sys.exit(f"perf scan error: {exc}")
if staged == src:
    shutil.copytree(src, dest, symlinks=True)
else:
    staged.rename(dest)
p = dest / "skills/bmode/bin/launch.sh"
shebang, rest = p.read_text(encoding="utf-8").split("\n", 1)
p.write_text(f'{shebang}\n[ "${{2-}}" != init ] || sleep 0.05\n{rest}', encoding="utf-8")
PY

echo "==> V2: fault injection (exact exit 1, INIT.L regressed and nothing outside INIT.{L,U,IO}, baseline unchanged)"
V2_OUT="${WORK}/v2.json"
set +e
python3 "${SCAN_PY}" run --state-dir "${LIVE_STATE}" --ru "${RU_BIN}" --src "${DELAYED_SRC}" --json >"${V2_OUT}"
RC_V2=$?
set -e
H_V2="$(sha256_file "${LIVE_STATE}/baseline.json")"
if [[ "${RC_V2}" -ne 1 || "${H_V2}" != "${H0}" ]]; then
    echo "FAIL V2: rc=${RC_V2} or baseline changed" >&2
    exit 1
fi
python3 - "${V2_OUT}" <<'PY'
import json, sys
d = json.loads(open(sys.argv[1]).read())
# INIT.L must regress. INIT.U and INIT.IO may regress with it: spawning external `sleep 0.05`
# adds ~18 KiB of process-load I/O (~31% of Rust `byte-stack init`) and can add CPU time after
# the sleep. Nothing outside INIT.{L,U,IO} may regress.
reg = set(d["regressed"])
assert "INIT.L" in reg and reg <= {"INIT.L", "INIT.U", "INIT.IO"}, (
    f"expected INIT.L (with optional INIT.U/INIT.IO), got {d['regressed']}"
)
PY
echo "  PASS V2 fault injection"

echo "==> V6: partial runs on delayed tree"
set +e
python3 "${SCAN_PY}" run --state-dir "${LIVE_STATE}" --ru "${RU_BIN}" --src "${DELAYED_SRC}" --only INIT >/dev/null
RC_V6_INIT=$?
set -e
if [[ "${RC_V6_INIT}" -ne 1 ]]; then
    echo "FAIL V6: --only INIT on delayed tree exited ${RC_V6_INIT} (expected 1)" >&2
    exit 1
fi
V6_ASSETS_OUT="${WORK}/v6_assets.txt"
python3 "${SCAN_PY}" run --state-dir "${LIVE_STATE}" --ru "${RU_BIN}" --src "${DELAYED_SRC}" --only ASSETS >"${V6_ASSETS_OUT}"
python3 - "${V6_ASSETS_OUT}" <<'PY'
import sys
txt = open(sys.argv[1]).read()
for m in ("L", "U", "M", "IO"):
    line = next((l for l in txt.splitlines() if l.startswith(f"INIT.{m}")), "")
    assert "not measured" in line, f"missing not measured for INIT.{m}: {line!r}"
PY
echo "  PASS V6 partial runs"

echo "==> V5: overwrite fires (init on delayed tree, then run --only INIT on clean tree)"
V5_STATE="${WORK}/v5-state"
mkdir -p "${V5_STATE}"
cp "${HOST_STATE}/calibration.json" "${V5_STATE}/calibration.json"
python3 "${SCAN_PY}" init --state-dir "${V5_STATE}" --ru "${RU_BIN}" --src "${DELAYED_SRC}"
cp "${V5_STATE}/baseline.json" "${WORK}/v5_before.json"
python3 "${SCAN_PY}" run --state-dir "${V5_STATE}" --ru "${RU_BIN}" --src "${PLUGIN_SRC}" --only INIT
python3 - "${WORK}/v5_before.json" "${V5_STATE}/baseline.json" <<'PY'
import json, sys
before = json.loads(open(sys.argv[1]).read())["scores"]
after = json.loads(open(sys.argv[2]).read())["scores"]
assert after["INIT"]["L"] > before["INIT"]["L"], "expected INIT.L to be raised"
# INIT.U and INIT.IO may be raised too, the mirror of V2 letting them regress. Neither may go down.
assert after["INIT"]["U"] >= before["INIT"]["U"], "INIT.U went down"
assert after["INIT"]["IO"] >= before["INIT"]["IO"], "INIT.IO went down"
for g, metrics in before.items():
    for m, val in metrics.items():
        if g == "INIT" and m in ("L", "U", "IO"):
            continue
        assert json.dumps(after[g][m]) == json.dumps(val), f"mark {g}.{m} changed: {val} -> {after[g][m]}"
PY
echo "  PASS V5 overwrite fires"

echo "All V1-V6 external checks passed."
