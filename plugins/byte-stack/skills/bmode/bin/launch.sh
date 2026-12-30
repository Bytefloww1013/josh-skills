#!/bin/sh
# Finds a compiled byte-stack program and runs it.
#
# Usage: launch.sh <byte-stack|byte-stack-hook> [arguments]
#
# It looks in this order and runs the first program that it finds:
#   1. $BYTE_STACK_BIN for byte-stack, $BYTE_STACK_HOOK_BIN for byte-stack-hook
#   2. <bmode skill>/bin/<os>-<arch>/
#   3. target/release/, then target/debug/, in a checkout of the source repository
#   4. the absolute folders on PATH, where `cargo install` puts it
#
# The program gets the plugin's folder in BYTE_STACK_PLUGIN_ROOT and the bmode skill's in BYTE_STACK_BMODE_DIR.
# Without a program, byte-stack exits with 127, and byte-stack-hook with 0, so that a host without it still works.
# skills/bmode/bin/ and skills/extract-assets/bin/ hold the same file. crates/byte-stack-core/src/launcher.rs uses the
# same order.
set -uf
unset CDPATH

tool=${1-}
case $tool in
	byte-stack) name=BYTE_STACK_BIN override=${BYTE_STACK_BIN-} ;;
	byte-stack-hook) name=BYTE_STACK_HOOK_BIN override=${BYTE_STACK_HOOK_BIN-} ;;
	*)
		echo "usage: launch.sh <byte-stack|byte-stack-hook> [arguments]" >&2
		exit 2
		;;
esac
shift

# Runs a system command. PATH can be empty or lack the system folders, so they come after it.
system() (
	PATH=${PATH:+$PATH:}/usr/bin:/bin
	"$@"
)

# This file can be a symlink. The limit ends a loop of links.
self=$0
links=0
while [ -L "$self" ] && [ "$links" -lt 40 ]; do
	target=$(system readlink "$self") || break
	case $target in
		/*) self=$target ;;
		*)
			# Without a slash, the link is in the current folder.
			case $self in
				*/*) self=${self%/*}/$target ;;
				*) self=$target ;;
			esac
			;;
	esac
	links=$((links + 1))
done
case $self in
	*/*) here=${self%/*} ;;
	*) here=. ;;
esac
skill=$(cd -P -- "${here:-/}/.." 2>/dev/null && pwd -P) || skill=
skills=${skill%/*}
plugin=${skills%/*}
bmode=
if [ "${skill##*/}" = bmode ]; then
	bmode=$skill
elif [ -n "$skills" ] && [ -f "$skills/bmode/SKILL.md" ]; then
	bmode=$skills/bmode
fi

unset BYTE_STACK_PLUGIN_ROOT BYTE_STACK_BMODE_DIR
if [ -n "$bmode" ]; then
	BYTE_STACK_BMODE_DIR=$bmode
	export BYTE_STACK_BMODE_DIR
fi
for host in claude codex antigravity; do
	if [ -n "$plugin" ] && [ -f "$plugin/.$host-plugin/plugin.json" ]; then
		BYTE_STACK_PLUGIN_ROOT=$plugin
		export BYTE_STACK_PLUGIN_ROOT
	fi
done

if [ -n "$override" ]; then
	case $override in
		/*) if [ -f "$override" ] && [ -x "$override" ]; then exec "$override" "$@"; fi ;;
	esac
	echo "$name is not the absolute path of an executable file" >&2
	[ "$tool" = byte-stack ] && exit 126
	exit 1
fi

try() {
	if [ -f "$1/$tool" ] && [ -x "$1/$tool" ]; then
		found=$1/$tool
		return 0
	fi
	return 1
}

find_program() {
	if [ -n "$bmode" ]; then
		case $(system uname -s 2>/dev/null) in
			Linux) os=linux ;;
			Darwin) os=darwin ;;
			*) os= ;;
		esac
		case $(system uname -m 2>/dev/null) in
			x86_64 | amd64) arch=x86_64 ;;
			aarch64 | arm64) arch=aarch64 ;;
			*) arch= ;;
		esac
		if [ -n "$os" ] && [ -n "$arch" ]; then
			try "$bmode/bin/$os-$arch" && return 0
		fi
		repo=${bmode%/*/*/*/*}
		if [ "$repo" != "$bmode" ] && [ -f "$repo/crates/byte-stack-core/Cargo.toml" ]; then
			try "$repo/target/release" && return 0
			try "$repo/target/debug" && return 0
		fi
	fi
	old_ifs=$IFS
	IFS=:
	for folder in ${PATH-}; do
		case $folder in
			/*) try "$folder" && break ;;
		esac
	done
	IFS=$old_ifs
	[ -n "$found" ]
}

found=
if find_program; then
	exec "$found" "$@"
fi
[ "$tool" = byte-stack-hook ] && exit 0
echo "byte-stack is not installed: run cargo install --locked --git https://github.com/Bytefloww1013/josh-skills byte-stack" >&2
exit 127
