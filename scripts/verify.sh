#!/usr/bin/env bash
# Runs every check for byte-stack and arch-skills, on a laptop and in CI. This file is the only list of the checks.
# Usage: bash scripts/verify.sh [--ci] [--base <ref>] [--jobs <n>] [--list] [--help]
#
#   --ci          leave out the checks that a shared runner can't run, and print each one with the reason
#   --base <ref>  measure "the change" from the merge base with this ref (default: origin/main). The change is every
#                 file that differs from the merge base, uncommitted and untracked files included.
#   --jobs <n>    run at most this many checks at the same time, from 1 to 999 (default: one per core, at most 12)
#   --list        print the path of each check, run nothing and exit. With --ci, print only the checks that --ci runs.
#
# Prints one line per check when it ends: ok, FAIL or skip, the check, and the seconds or the reason. The output of
# each failed check follows the list.
# Exit: 0 when no check fails, 1 when one fails, 2 for a bad option or a base that can't be resolved.
# Needs: bash, git, python3, rg and cargo 1.89 or later with rustfmt and clippy. Some tests skip themselves when claude, codex or node is not on PATH.
# Left out: tests/check_byte_stack_claude_live.py. It spends model turns, so run it by hand.
set -euo pipefail

# Git sets these for its own hooks, where they would point this script and its checks at another repository.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY

# CDPATH is cleared so that `cd` can't land in another folder that also holds `scripts/`.
CDPATH="" cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

# Without --jobs, at most this many checks run at the same time, and never more than there are cores.
MAX_JOBS=12

VERSION_CHECK=scripts/check_arch_skills_version.py
PERF=tests/test_byte_stack_perf.py
PERF_RU=tests/test_byte_stack_perf_ru.py
ANTIGRAVITY=tests/test_antigravity_plugin_install.py
EVALS=tests/test_evals.py
EROSION=plugins/arch-skills/skills/pr-erosion-check/scripts/test_erosion_scan.py
RUST=Cargo.toml

# The checks that take longest start first, so that none of them runs on alone at the end.
SLOW_FIRST=("$RUST" "$EVALS" "$EROSION" tests/test_byte_stack_extract.py tests/test_byte_stack_perf_deterministic.py)
# A pattern that matches nothing stays in the list as written, and that check then fails.
CHECKS=(
  tests/test_*.py
  plugins/arch-skills/hooks/test_pre_pr_reminder.py
  "$EROSION"
  plugins/arch-skills/check-copies.sh
  "$VERSION_CHECK"
  "$RUST"
)

die() {
  echo "verify: $1" >&2
  exit 2
}

# Prints the changed files that match the given pathspecs. A renamed file counts under both names.
changed() {
  git diff --name-only --no-renames "$VERIFY_MERGE_BASE" -- "$@" &&
    git ls-files --others --exclude-standard -- "$@"
}

check_arch_skills_version() {
  local files
  files=$(changed plugins/arch-skills/hooks.json plugins/arch-skills/hooks plugins/arch-skills/skills \
    ':(exclude,glob)**/test_*.py') || return 1
  if [ -z "$files" ]; then
    echo "The change touches no hooks.json, hook or skill of arch-skills."
    return 0
  fi
  python3 "$VERIFY_VERSION_CHECK" "$VERIFY_BASE_SHA"
}

# Checks the Rust workspace. The second clippy run also reads the tests and the code behind the test-util feature.
# Some Python tests run programs from target/debug at the same time. They build them with the command in
# tests/cargo_build.py, so that the `cargo test` here finds the same programs and doesn't replace them.
#
# The tests start first and take the lock of the target folder. They free it when they are built, so clippy runs at the
# same time as the tests. Bash makes a background job ignore Ctrl-C, and the trap takes that back.
check_rust() {
  local tests lints=0
  (trap - INT QUIT && exec cargo test --locked) &
  tests=$!
  cargo fmt --all --check &&
    cargo clippy --locked -- -D warnings &&
    cargo clippy --locked --all-targets --all-features -- -D warnings || lints=1
  wait "$tests" && [ "$lints" = 0 ]
}

run_check() {
  case "$1" in
    "$VERIFY_RUST") check_rust ;;
    "$VERIFY_VERSION_CHECK") check_arch_skills_version ;;
    "$VERIFY_ANTIGRAVITY") python3 "$1" ;; # a script, not a unittest module
    tests/*.py) PYTHONPATH=tests python3 -m unittest "$(basename "$1" .py)" ;;
    *.py) python3 "$1" ;;
    *) bash "$1" ;;
  esac
}

# Runs one check, prints its result line and records both. A check that is killed records nothing, so it fails, and
# the end of this file prints its line.
report_check() {
  local file=$VERIFY_TMP/${1//\//_} start=$SECONDS result=FAIL
  if run_check "$1" >"$file.log" 2>&1 </dev/null; then
    result=ok
    : >"$file.ok"
  fi
  printf '%-4s  %s  %ss\n' "$result" "$1" "$((SECONDS - start))"
  : >"$file.line"
}

run_all() { # <jobs> <check>...
  local jobs=$1
  shift
  # xargs keeps the checks in the foreground, so Ctrl-C stops them too. Its exit code is not used: the loop at the
  # end of this file looks for the record of each check. The subshell takes the signal when a check kills its parent:
  # xargs starts no further check after a command that a signal ended.
  printf '%s\0' "$@" | xargs -0 -n 1 -P "$jobs" bash -c '(report_check "$1"); true' _ || true
}

ci=false
list=false
base=origin/main
jobs=
while [ $# -gt 0 ]; do
  case "$1" in
    --ci) ci=true ;;
    --list) list=true ;;
    --base)
      [ $# -ge 2 ] || die "--base needs a ref"
      base=$2
      shift
      ;;
    --jobs)
      [[ "${2-}" =~ ^[1-9][0-9]{0,2}$ ]] || die "--jobs needs a whole number from 1 to 999"
      jobs=$2
      shift
      ;;
    -h | --help)
      sed -n '2,/^[^#]/{/^#/s/^# \{0,1\}//p;}' scripts/verify.sh
      exit 0
      ;;
    *) die "unknown option. Run bash scripts/verify.sh --help for the options" ;;
  esac
  shift
done

if [ "$list" = true ] && [ "$ci" = false ]; then
  printf '%s\n' "${CHECKS[@]}"
  exit 0
fi

VERIFY_BASE_SHA=$(git rev-parse --verify --quiet "$base^{commit}") ||
  die "the base ref can't be resolved. Fetch it (git fetch origin main), or name another one with --base"
VERIFY_MERGE_BASE=$(git merge-base "$VERIFY_BASE_SHA" HEAD) ||
  die "HEAD and the base ref have no common commit. In a shallow clone, run git fetch --unshallow"
VERIFY_TMP=$(mktemp -d)
trap 'rm -rf -- "$VERIFY_TMP"' EXIT
# The checks share compiled Python modules, and leave no __pycache__ in the checkout.
export PYTHONPYCACHEPREFIX=$VERIFY_TMP/pycache
VERIFY_VERSION_CHECK=$VERSION_CHECK
VERIFY_ANTIGRAVITY=$ANTIGRAVITY
VERIFY_RUST=$RUST
export VERIFY_BASE_SHA VERIFY_MERGE_BASE VERIFY_TMP VERIFY_VERSION_CHECK VERIFY_ANTIGRAVITY VERIFY_RUST
export -f changed check_arch_skills_version check_rust run_check report_check

# Prints why a check is left out of this run, or nothing when it runs.
skip_reason() {
  case "$1" in
    "$PERF")
      if [ "$ci" = true ]; then
        echo "it runs the ru launcher and samples the host, which depend on the machine"
      fi
      ;;
    "$PERF_RU")
      if [ "$ci" = true ]; then
        echo "it limits CPU time and memory, which vary on a shared runner"
      fi
      ;;
    "$ANTIGRAVITY")
      if [ "$ci" = true ]; then
        echo "it needs the agy program, which a runner does not have"
      elif ! command -v agy >/dev/null; then
        echo "it needs the agy program, which is not on PATH"
      fi
      ;;
    "$EVALS")
      if [ "$ci" = true ]; then
        local files
        files=$(changed evals) || return 1
        [ -n "$files" ] || echo "the change does not touch evals/"
      fi
      ;;
  esac
}

slow=()
together=()
alone=()
skipped=0
for check in "${CHECKS[@]}"; do
  reason=$(skip_reason "$check") || die "git can't list the changed files"
  if [ "$list" = true ]; then
    [ -n "$reason" ] || printf '%s\n' "$check"
  elif [ -n "$reason" ]; then
    printf 'skip  %s  %s\n' "$check" "$reason"
    skipped=$((skipped + 1))
  elif [ "$check" = "$PERF_RU" ]; then
    alone+=("$check") # it limits the CPU time and the memory of real processes
  elif [[ " ${SLOW_FIRST[*]} " == *" $check "* ]]; then
    slow+=("$check")
  else
    together+=("$check")
  fi
done

[ "$list" = false ] || exit 0

if [ -z "$jobs" ]; then
  cores=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)
  jobs=$((cores < MAX_JOBS ? cores : MAX_JOBS))
fi
run_all "$jobs" ${slow[@]+"${slow[@]}"} "${together[@]}"
[ "${#alone[@]}" -eq 0 ] || run_all 1 "${alone[@]}"

failed=()
for check in ${slow[@]+"${slow[@]}"} "${together[@]}" ${alone[@]+"${alone[@]}"}; do
  [ -e "$VERIFY_TMP/${check//\//_}.line" ] || printf 'FAIL  %s  it was killed or did not start\n' "$check"
  [ -e "$VERIFY_TMP/${check//\//_}.ok" ] || failed+=("$check")
done
for check in ${failed[@]+"${failed[@]}"}; do
  printf '\n== FAIL %s\n' "$check"
  cat -- "$VERIFY_TMP/${check//\//_}.log" || true
done

ran=$((${#CHECKS[@]} - skipped))
if [ "${#failed[@]}" -gt 0 ]; then
  printf '\nverify: %s of %s checks failed, %s skipped\n' "${#failed[@]}" "$ran" "$skipped"
  printf '  %s\n' "${failed[@]}"
  exit 1
fi
printf '\nverify: %s checks passed, %s skipped\n' "$ran" "$skipped"
