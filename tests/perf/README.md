# Byte Stack performance scan

This folder measures the offline Byte Stack scripts and hooks from real runs (`merge_gate.py`, `pr_review_status.py` and `run_dir_usage.py` are excluded). It scores 32 categories across 8 groups and 4 metrics, stores one local high-water mark per category, and fails when any category regresses past its noise fence.

Nothing in this folder ships inside `plugins/byte-stack/`.

## Prerequisites

Install these tools on Linux before running live scans:

- `gcc` to build `tests/perf/ru.c`
- `python3` 3.9 or newer
- `hyperfine` 1.19.0 on `PATH`

Compile the `ru` launcher from the repository root:

```sh
gcc -O2 -Wall -Wextra -Werror -o tests/perf/ru tests/perf/ru.c
```

The `ru` binary stays untracked. Running `scan.py` without a compiled `ru` binary exits with code 2.

## Run a calibration, init, and scan

Local state lives under `${XDG_STATE_HOME:-$HOME/.local/state}/byte-stack-perf/`. Nothing host-specific goes into Git.

1. Run back-to-back A/A calibration scans on a quiet machine (1-minute load average at or below 1.0; `--runs` defaults to `calibration_runs` in `config.json`, which is 8):

```sh
python3 tests/perf/scan.py calibrate --runs 8
```

Calibration computes frozen anchors with per-metric floors (`g = max(0.5 * p50, floor)` where `floor` is `1e-6` s for `L`, `1.0` us for `U`, `1.0` KiB for `M`, and `1.0` byte for `IO`; `k = max(4 * p95, 8 * g)`), per-category noise fences (`eps_c = max(2.0, 6.0 * IQR)`), a canary median, and the host fingerprint, then runs a pairwise A/A check. Because the pairwise check compares every two runs, the fence must span the full range of eight runs, about 2.5 IQRs at the median and up to 4 or more, not Tukey's 1.5 outlier distance from a quartile. If any pair triggers a false regression or a false raise, calibration fails with exit code 2 and writes no file.

2. Initialize the local baseline (`init` refuses to overwrite an existing `baseline.json` unless `--force` is passed):

```sh
python3 tests/perf/scan.py init
```

3. Run a regression scan after code changes:

```sh
python3 tests/perf/scan.py run
```

Common flags for `run`:

- `--only GROUP` or `--only GROUP.METRIC,...` measures and judges only the named categories, and prints the remaining categories as `not measured`.
- `--quick` runs every group except `SUITE`.
- `--no-update` prints the verdict and skips writing `baseline.json` even when marks improve.
- `--src DIR` benchmarks an alternate `plugins/byte-stack` directory.
  If Git tracks files in `DIR`, the scan uses their working tree contents and skips untracked and ignored files.
  Run `git add` on new files to include them in the benchmark.
  If Git tracks no files in `DIR`, the scan uses the directory as is.
- `--json` prints the structured report as JSON.

## Categories and scoring

The scan scores 8 groups across 4 metrics (`L` for p95 wall time, `U` for p95 CPU time, `M` for p95 peak RSS, and `IO` for median `rchar + wchar`).

| Group | Weight | Targets |
| --- | --- | --- |
| `HOOK_HOT` | 0.35 | `guard.py` (no-op, 64 KiB, 1 MiB, 4 MiB, 8 MiB with boundary), `plugin-drift-guard.py`, `claims-guard.py` |
| `ASSETS` | 0.15 | `assets.py` (`list-playbooks`, `resolve`, `record`, `check`) |
| `HOOK_LIFECYCLE` | 0.10 | `guard.py` (`UserPromptSubmit`, pending `PreToolUse`, `PreCompact`, `SessionStart`), `plugin-drift-guard.py` (`SessionStart`) |
| `BRIEFS` | 0.10 | `fill-brief.py`, `check-report.py`, `check-report.py --summary` |
| `EXTRACT` | 0.10 | `extract_assets.py` (`inventory` on a 300-file repo, `schema`) |
| `CAPTURE` | 0.08 | `capture_playbook.py` (`validate`, `write --dry-run`, `schema`) |
| `SUITE` | 0.08 | `check-handoff-guard.py`, `check-plugin-drift-guard.py`, `check-claims-guard.py` |
| `INIT` | 0.04 | `init.py` (fresh and already initialized) |

Metric weights are `L` 0.50, `U` 0.20, `M` 0.15, and `IO` 0.15. The weighted composite is informational only.

Each benchmark sub-score uses `s(v) = 100 * clamp(ln(k / v) / ln(k / g), 0, 1)`. A category score is the worst benchmark score in its group. A wrong exit code or a changed normalized stdout digest compared against `tests/perf/expected.json` sets the category score to 0 and fails the scan.

Each timed benchmark runs across 4 rounds in rotating order. Within a run, `scoring.py` computes a distribution-free 95% confidence interval from exact binomial order statistics (`l=184, u=197` at `n=200`; `l=90, u=100` at `n=100`). Raw samples stay in `${XDG_STATE_HOME:-$HOME/.local/state}/byte-stack-perf/runs/` (newest 3 folders kept), never in `baseline.json`.

## Regression and baseline rules

- A category regresses when its optimistic score falls below `H_c - eps_c`, or when its error gate trips. Any regression exits with code 1 even if the composite rose.
- A category mark rises to its point score only when nothing regressed and its pessimistic score exceeds `H_c + eps_c`.
- Marks never move down.
- `baseline.py` validates every baseline on load and save with its stdlib validator (matching `tests/perf/baseline.schema.json`, which the test suite and `verify_scan.sh` also verify directly with `Draft202012Validator` when `jsonschema` is installed) and writes updates with a temporary file, `fsync`, and `os.replace`.

## Exit codes

| Code | Meaning | Baseline write |
| --- | --- | --- |
| `0` | Pass (no regressions) | Only when at least one category improved past `H_c + eps_c` and `--no-update` is unset |
| `1` | Regression or error gate tripped | Never |
| `2` | Harness, fixture, selector, schema, hash, or host-fitness error | Never |

Host-fitness errors include a 1-minute load average that stays above 1.0 for 180 seconds, canary median drift above 10%, a missing `ru` binary, an unknown selector, or a mismatch in host fingerprint, `config.json` hash, or `calibration.json` hash. The host fingerprint hashes CPU model, core count, scaling governor, kernel major version, Python version, and `hyperfine` version, with no hostname or username.

Before each scan and each calibration run, `scan.py` waits up to 180 seconds for the 1-minute load average to drop to the limit. A previous run can raise that average on an idle host. When the wait starts, `scan.py` writes one line to `stderr`. If the load average stays above the limit after 180 seconds, `scan.py` exits with code 2.

## Regenerate expected digests

`tests/perf/expected.json` pins the deterministic fixture digest and the normalized stdout SHA-256 of every configured benchmark (expected exit codes live solely in `tests/perf/config.json`). Regenerate it whenever a Byte Stack script's stdout or `tests/perf/fixtures.py` changes intentionally:

```sh
python3 tests/perf/fixtures.py expected plugins/byte-stack
```

Pass `--out <path>` to write to another file, or `--out -` to print the JSON to stdout. Inspect the `git diff` of `tests/perf/expected.json` before committing so unintended output changes are not masked.

## Verify the scan

Run the synthetic unit suite without `hyperfine`:

```sh
python3 -m unittest tests/test_byte_stack_perf.py
```

Run the offline external checks (compiling `ru.c`, V4 schema validation, V3 missing `ru`, and V6 unknown selector):

```sh
bash tests/perf/verify_scan.sh --offline
```

On a calibrated host with `hyperfine` 1.19.0 on `PATH`, run the full V1 through V6 external verification:

```sh
bash tests/perf/verify_scan.sh
```
