#!/usr/bin/env bash
# Builds the programs of byte-stack and arch-skills and puts them into the plugins, each with a SHA-256 list.
#
# Usage: bash scripts/stage-plugin-bins.sh [--target <triple>]
#
# The default target is x86_64-unknown-linux-gnu. That is the only platform a pull request has to commit.
# The programs go to <os>-<arch>/ below plugins/byte-stack/skills/bmode/bin/ and plugins/arch-skills/hooks/bin/.
# SHA256SUMS in each of the two folders lists all platforms.
# The same commit and Rust version give the same bytes, and no path of this machine is in them.
# Needs cargo, rustc and the target's linker. After it, run python3 tests/test_byte_stack_distribution.py
# and python3 tests/test_arch_skills_distribution.py.
set -euo pipefail

ROOT=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
target=x86_64-unknown-linux-gnu

fail() {
	echo "stage-plugin-bins: $1" >&2
	exit 1
}

while (($#)); do
	case $1 in
		--target)
			(($# > 1)) || fail "--target needs a triple"
			target=$2
			shift 2
			;;
		-h | --help)
			sed -n '2,/^set /{/^set /d;s/^# \{0,1\}//;p}' "${BASH_SOURCE[0]}"
			exit 0
			;;
		*) fail "unknown argument, see --help" ;;
	esac
done

case $target in
	x86_64-unknown-linux-gnu) platform=linux-x86_64 ;;
	aarch64-unknown-linux-gnu) platform=linux-aarch64 ;;
	x86_64-apple-darwin) platform=darwin-x86_64 ;;
	aarch64-apple-darwin) platform=darwin-aarch64 ;;
	*) fail "no folder for this target: use x86_64 or aarch64 with unknown-linux-gnu or apple-darwin" ;;
esac

if command -v sha256sum >/dev/null; then
	sha256=(sha256sum)
elif command -v shasum >/dev/null; then
	sha256=(shasum -a 256)
else
	fail "sha256sum or shasum is not on PATH"
fi

cd "$ROOT"
# The last matching rule wins, so the widest folder comes first.
flags=(
	"--remap-path-prefix=$HOME=/build"
	"--remap-path-prefix=$(rustc --print sysroot)=/rust"
	"--remap-path-prefix=${CARGO_HOME:-$HOME/.cargo}=/cargo"
	"--remap-path-prefix=$ROOT=/src"
)
CARGO_ENCODED_RUSTFLAGS=$(IFS=$'\x1f' && printf '%s' "${flags[*]}")
export CARGO_ENCODED_RUSTFLAGS
out="$ROOT/target/stage"
cargo build --locked --release --workspace --target "$target" --target-dir "$out"

staged=0
# Puts the programs that the workspace has into a plugin's folder: stage <folder> <program>...
stage() {
	local bin=$ROOT/$1 program built=()
	shift
	for program in "$@"; do
		[[ -f $out/$target/release/$program ]] && built+=("$program")
	done
	((${#built[@]})) || return 0
	mkdir -p "$bin/$platform"
	for program in "${built[@]}"; do
		# A new file and a rename, so that a running copy keeps its bytes.
		cp "$out/$target/release/$program" "$bin/$platform/.$program.new"
		chmod 755 "$bin/$platform/.$program.new"
		mv -f "$bin/$platform/.$program.new" "$bin/$platform/$program"
	done
	# The shell sorts the names before it starts the command, so the locale has to be set for the shell itself.
	(
		export LC_ALL=C
		cd "$bin"
		"${sha256[@]}" */* >SHA256SUMS.new
		mv -f SHA256SUMS.new SHA256SUMS
		cat SHA256SUMS
	)
	staged=1
}
stage plugins/byte-stack/skills/bmode/bin byte-stack byte-stack-hook
stage plugins/arch-skills/hooks/bin arch-skills-hook
((staged)) || fail "the workspace has no program for a plugin, so nothing changed"
