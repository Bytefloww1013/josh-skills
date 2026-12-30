#!/bin/sh
# Finds the compiled arch-skills-hook and runs it. A hook event comes on standard input.
#
# It looks in this order and runs the first program that it finds:
#   1. $ARCH_SKILLS_HOOK_BIN, an absolute path
#   2. <os>-<arch>/ beside this file
#   3. target/release/, then target/debug/, in a checkout of the source repository
#   4. the absolute folders on PATH, where `cargo install` puts it
#
# Without a program it exits with 0 and prints nothing, so that a host without one still works.
# It follows the byte-stack launcher, skills/bmode/bin/launch.sh in that plugin.
set -uf
unset CDPATH
tool=arch-skills-hook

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
bin=$(cd -P -- "${here:-/}" 2>/dev/null && pwd -P) || bin=

override=${ARCH_SKILLS_HOOK_BIN-}
if [ -n "$override" ]; then
	case $override in
		/*) if [ -f "$override" ] && [ -x "$override" ]; then exec "$override"; fi ;;
	esac
	echo "ARCH_SKILLS_HOOK_BIN is not the absolute path of an executable file" >&2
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
	if [ -n "$bin" ]; then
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
			try "$bin/$os-$arch" && return 0
		fi
		repo=${bin%/*/*/*/*}
		if [ "$repo" != "$bin" ] && [ -f "$repo/crates/$tool/Cargo.toml" ]; then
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
	exec "$found"
fi
exit 0
