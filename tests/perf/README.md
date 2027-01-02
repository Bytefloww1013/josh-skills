# Byte Stack performance scan

This folder measures the compiled Byte Stack programs from real runs. Every benchmark but one starts `byte-stack` or `byte-stack-hook` through `launch.sh`, the same way a skill or a hook does. The exception is `pre_pr_reminder`, which starts the PR reminder hook of the arch-skills plugin through its own `launch.sh`. No benchmark uses the network: `merge-gate` reads a fixed pull request from a fake `gh`. `pr-review-status` and `check-claims` have no benchmark of their own.

The scan scores 32 categories across 8 groups and 4 metrics, stores one local high-water mark per category, and fails when any category regresses past its noise fence.

Nothing in this folder ships inside `plugins/byte-stack/`.

## Prerequisites

Install these tools on Linux before running live scans:

- `gcc` to build `tests/perf/ru.c`
- `python3` 3.9 or newer
- `hyperfine` 1.19.0 on `PATH`

The scan runs the programs committed in `plugins/byte-stack/skills/bmode/bin/`. After you change a crate, run `bash scripts/stage-plugin-bins.sh` before you scan, or the scan measures the old program.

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

On a hybrid CPU with separate performance and efficiency cores under the `powersave` governor, Linux can move the short canary between core classes and trip the 10% canary-drift check. On those hosts, prefix `calibrate`, `init`, `run`, and `verify_scan.sh` with `taskset -c 0` so every scan shares one core class.

Calibration computes frozen anchors with per-metric floors, per-category noise fences (`eps_c = max(2.0, 6.0 * IQR)`), a canary median, and the host fingerprint. The anchor floors use `g = max(0.5 * p50, floor)` (where `floor` is `1e-6` s for `L`, `1.0` us for `U`, `1.0` KiB for `M`, and `1.0` byte for `IO`) and `k = max(4 * p95, 8 * g)`, with `p50` taken from all calibration samples and `p95` taken as the median of per-round `p95` values across all calibration rounds. Calibration then runs a pairwise A/A check. Because the pairwise check compares every two runs, the fence must span the full range of eight runs, about 2.5 IQRs at the median and up to 4 or more, not Tukey's 1.5 outlier distance from a quartile. Calibration never drops outlier runs. If any pair triggers a false regression or a false raise, calibration fails with exit code 2 and writes no file.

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
  `pre_pr_reminder` always runs from this checkout.
- `--json` prints the structured report as JSON.

## Categories and scoring

The scan scores 8 groups across 4 metrics (`L` for p95 wall time, `U` for p95 CPU time, `M` for p95 peak RSS, and `IO` for median `rchar + wchar`).

| Group | Weight | Targets |
| --- | --- | --- |
| `HOOK_HOT` | 0.35 | `byte-stack-hook` through `launch.sh` (no-op, 64 KiB, 1 MiB, 4 MiB, 8 MiB with boundary, two clean Bash calls) |
| `ASSETS` | 0.15 | `byte-stack assets` (`list-playbooks`, `resolve`, `record`, `check`), `byte-stack run-dir-usage` on 20 run folders |
| `HOOK_LIFECYCLE` | 0.10 | `byte-stack-hook` (`UserPromptSubmit`, pending `PreToolUse`, `PreCompact`, `SessionStart` after a compaction and at startup), `arch-skills-hook` on `gh pr create` |
| `BRIEFS` | 0.10 | `byte-stack fill-brief`, `byte-stack check-report` (with and without `--summary`), `byte-stack merge-gate` with a fake `gh` |
| `EXTRACT` | 0.10 | `byte-stack extract-assets` (`inventory` on a 300-file repo, `schema`), `byte-stack audit plan` |
| `CAPTURE` | 0.08 | `byte-stack capture-playbook` (`validate`, `write --dry-run`, `schema`) |
| `SUITE` | 0.08 | `byte-stack-hook` on a post whose claims file starts a CHECK |
| `INIT` | 0.04 | `byte-stack init` (fresh and already initialized) |

Metric weights are `L` 0.50, `U` 0.20, `M` 0.15, and `IO` 0.15. The weighted composite is informational only.

Each benchmark sub-score uses `s(v) = 100 * clamp(ln(k / v) / ln(k / g), 0, 1)`. A category score is the worst benchmark score in its group. A wrong exit code or a changed normalized stdout digest compared against `tests/perf/expected.json` sets the category score to 0 and fails the scan.

Each timed benchmark runs across 4 rounds in rotating order (`200` runs at `50` per round for most targets, `100` runs at `25` per round for `EXTRACT` and `SUITE`). `sampler.py` records both flat `samples` arrays and per-round `round_samples` arrays in `samples.json`. Within a run, `scoring.py` computes the target quantile inside each round (`p95` for `L`, `U`, and `M`; `p50` for `IO`), takes the median of the four round quantiles as the point estimate, and uses exact binomial order-statistic bounds across the rounds (`order_stat_bounds(4, 0.50, alpha=0.05) = (1, 4)`, the minimum and maximum round quantile) for `opt` and `pes`. A short host burst confined to one round shifts one round quantile, not the cross-round median. When a sample record has no `round_samples` or only one round, `scoring.py` falls back to flat-sample order-statistic bounds (`l=184, u=197` at `n=200`; `l=90, u=100` at `n=100` for `p=0.95`). Raw samples stay in `${XDG_STATE_HOME:-$HOME/.local/state}/byte-stack-perf/runs/` (newest 3 folders kept), never in `baseline.json`.

## Detectable slowdown and measured pass rate

A uniform slowdown factor `r` lowers every benchmark score by `100 * ln(r) / ln(k / g)`. The gate fails a category when its optimistic score `opt` falls below `H_c - eps_c`, so the slowdown must drop the score by `eps_c + (opt - point)` to trigger a regression.

Measured on a quiet Linux 7 laptop (Intel Core Ultra 7 255U, `powersave` governor, Python 3.14.4, `hyperfine` 1.19.0), 4 of 4 consecutive fresh 8-run calibrations passed (3 unpinned in 1237 s, 1313 s, and 1348 s, plus 1 pinned with `taskset -c 0` in 1190 s). On those same four sample sets, the previous pooled-p95 rule failed 4 of 4 times (19, 40, 55, and 6 pair violations).

Across the 3 unpinned calibrations, the median detectable uniform slowdown across all 32 categories is 6.8% (4.2% minimum to 38.0% maximum). Across the 8 `L` categories, the median is 20.1%.

| Group | `L` (`eps`, detect) | `U` (`eps`, detect) | `M` (`eps`, detect) | `IO` (`eps`, detect) |
| --- | --- | --- | --- | --- |
| `HOOK_HOT` | `6.12`, 19.8% | `3.75`, 17.5% | `2.00`, 4.6% | `2.00`, 4.3% |
| `HOOK_LIFECYCLE` | `6.05`, 20.5% | `7.63`, 25.4% | `2.00`, 4.5% | `2.00`, 4.2% |
| `ASSETS` | `8.23`, 27.4% | `10.02`, 32.6% | `2.00`, 4.6% | `2.00`, 4.3% |
| `BRIEFS` | `3.27`, 9.0% | `4.07`, 11.0% | `2.00`, 4.6% | `2.00`, 4.3% |
| `CAPTURE` | `8.71`, 27.9% | `9.52`, 30.0% | `2.00`, 4.6% | `2.00`, 4.3% |
| `EXTRACT` | `6.74`, 19.0% | `5.92`, 16.9% | `2.00`, 4.7% | `2.00`, 4.2% |
| `INIT` | `10.65`, 36.1% | `11.21`, 38.0% | `2.00`, 4.6% | `2.00`, 4.3% |
| `SUITE` | `6.80`, 18.1% | `7.03`, 18.3% | `2.00`, 4.7% | `2.00`, 4.3% |

On the same hybrid CPU pinned with `taskset -c 0`, canary spread across 6 consecutive checks dropped from 24.8% to 3.0%, so live `verify_scan.sh` V1 through V6 passed. Turbo frequency swing on core 0 widened the single-core `L` and `U` fences (15.0% median across all 32 categories, 43.2% median across `L`). On a host with a fixed clock or uniform cores, `eps` stays smaller.

## Regression and baseline rules

- A category regresses when its optimistic score falls below `H_c - eps_c`, or when its error gate trips. Any regression exits with code 1 even if the composite rose.
- A category mark rises to its point score only when nothing regressed and its pessimistic score exceeds `H_c + eps_c`.
- Marks never move down.
- When the baseline's commit is older than the measured commit, or is not in its history, `run` prints a warning on stderr. The warning does not change the verdict or the exit code. To measure a new baseline, run `python3 tests/perf/scan.py init --force`.
- `baseline.py` validates every baseline on load and save with its stdlib validator (matching `tests/perf/baseline.schema.json`, which the test suite and `verify_scan.sh` also verify directly with `Draft202012Validator` when `jsonschema` is installed) and writes updates with a temporary file, `fsync`, and `os.replace`.

## Exit codes

| Code | Meaning | Baseline write |
| --- | --- | --- |
| `0` | Pass (no regressions) | Only when at least one category improved past `H_c + eps_c` and `--no-update` is unset |
| `1` | Regression or error gate tripped | Never |
| `2` | Harness, fixture, selector, schema, hash, or host-fitness error | Never |

Host-fitness errors include a 1-minute load average that stays above 1.0 for 180 seconds, canary median drift above 10%, a missing `ru` binary, an unknown selector, or a mismatch in host fingerprint, `config.json` hash, or `calibration.json` hash. The host fingerprint hashes CPU model, core count, scaling governor, kernel major version, Python version, `hyperfine` version, and the `rustc` and `cargo` versions, with no hostname or username. A host without `rustc` or `cargo` records `missing` for it. After a Rust update, the fingerprint no longer matches, so calibrate again and run `init --force`.

Before each scan and each calibration run, `scan.py` waits up to 180 seconds for the 1-minute load average to drop to the limit. A previous run can raise that average on an idle host. When the wait starts, `scan.py` writes one line to `stderr`. If the load average stays above the limit after 180 seconds, `scan.py` exits with code 2.

## Regenerate expected digests

`tests/perf/expected.json` pins the deterministic fixture digest and the normalized stdout SHA-256 of every configured benchmark (expected exit codes live solely in `tests/perf/config.json`). Regenerate it whenever the stdout of a benchmarked program or `tests/perf/fixtures.py` changes intentionally:

```sh
python3 tests/perf/fixtures.py expected plugins/byte-stack
```

Pass `--out <path>` to write to another file, or `--out -` to print the JSON to stdout. Inspect the `git diff` of `tests/perf/expected.json` before committing so unintended output changes are not masked.

## Verify the scan

Run the unit and synthetic suite without `hyperfine`:

```sh
PYTHONPATH=tests python3 -m unittest test_byte_stack_perf_deterministic test_byte_stack_perf test_byte_stack_perf_ru
```

The suite splits into three modules by what each test depends on:

- `test_byte_stack_perf_deterministic` holds the machine-independent tests, including the `tests/perf/expected.json` digest checks. `scripts/verify.sh --ci` runs it on every pull request.
- `test_byte_stack_perf` holds the tests that compile and run `ru` or sample the live host. `scripts/verify.sh --ci` skips it.
- `test_byte_stack_perf_ru` holds the two tests that limit the CPU time and the memory of a real process. `scripts/verify.sh` runs it after the other checks end so their load cannot raise those numbers, and `--ci` skips it.

Run the offline external checks (compiling `ru.c`, V4 schema validation, V3 missing `ru`, and V6 unknown selector):

```sh
bash tests/perf/verify_scan.sh --offline
```

On a calibrated host with `hyperfine` 1.19.0 on `PATH`, run the full V1 through V6 external verification:

```sh
bash tests/perf/verify_scan.sh
```
