#!/usr/bin/env python3
"""Measure the run folders under a runs root and flag any that hold more than --max-gb, most often build output.

usage: python3 run_dir_usage.py <runs root> [--max-gb N] [--top N] [--json]

The runs root is the directory that holds one folder per task (the parent of a brief's RUN_DIR). Each immediate
subdirectory is a run dir. For each one the script sums the sizes of its regular files and lists the heaviest build dirs
inside it (target, node_modules, package caches and the like), largest first.

Sizes are apparent file sizes. Symlinks are never followed, and a file with several hard links counts once in each run
dir and build dir that holds it, as du counts it; a link from outside a run dir never hides its bytes from that run dir.
GB means GiB (1024^3 bytes); --max-gb takes a fraction, for example 0.5.

Exit: 0 when every run dir is within the limit, 1 when any exceeds it (each one is named), 2 when the check could not
measure (bad argument, a root that is a symlink or not a directory, or a directory or file it could not read). Treat exit 2
as a failed check, the same as exit 1. Errors print fixed text that names the input by its role, never its value. The
script only reads: it never deletes, moves or writes a file. Remove build output only with the user's authorization, and
keep the reports and logs beside it.
Needs: python3 3.9+.
"""
import argparse
import json
import math
import os
import stat
import sys

BUILD_DIRS = {
    "target", "node_modules", "build", "dist", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".cache", ".cargo", ".rustup", ".npm", ".pnpm-store", ".yarn", ".gradle", ".m2", "tmp", ".tmp",
}
GIB = 1024 ** 3


def entries(path, missing_ok=True):
    """The entries of a directory, sorted by name. A directory that vanished during the scan has none; any other error
    propagates, so an incomplete scan fails the check instead of passing it."""
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except FileNotFoundError:
        if missing_ok:
            return []
        raise


def file_info(entry):
    """A regular file's stat result, or None for anything else or a file that vanished during the scan."""
    try:
        info = entry.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


class Tally:
    """A byte count that counts each inode once. Each run dir, each build dir and the root have their own, so a hard
    link shared with another tally never hides bytes from this one."""

    def __init__(self):
        self.bytes, self.seen = 0, set()

    def add(self, info):
        if info.st_nlink > 1:
            key = (info.st_dev, info.st_ino)
            if key in self.seen:
                return
            self.seen.add(key)
        self.bytes += info.st_size


def run_dir_bytes(path, root, total, builds):
    """A run dir's total. Each build dir found in it is measured whole and appended to builds; every file also goes
    into the root total."""
    run, build_tallies, stack = Tally(), [], [(path, None)]
    while stack:
        current, build = stack.pop()
        for entry in entries(current):
            if entry.is_dir(follow_symlinks=False):
                if build is None and entry.name in BUILD_DIRS:
                    found = Tally()
                    build_tallies.append((os.path.relpath(entry.path, root).replace(os.sep, "/"), found))
                    stack.append((entry.path, found))
                else:
                    stack.append((entry.path, build))
                continue
            info = file_info(entry)
            if info is None:
                continue
            run.add(info)
            total.add(info)
            if build is not None:
                build.add(info)
    builds.extend({"path": rel, "bytes": tally.bytes} for rel, tally in build_tallies)
    return run.bytes


def measure(root, max_bytes, top):
    """Raises OSError when a directory or file under root cannot be read."""
    total, runs, builds = Tally(), [], []
    for entry in entries(root, missing_ok=False):
        if entry.is_dir(follow_symlinks=False):
            size = run_dir_bytes(entry.path, root, total, builds)
            runs.append({"name": entry.name, "bytes": size, "over": size > max_bytes})
        else:
            info = file_info(entry)
            if info is not None:
                total.add(info)
    runs.sort(key=lambda r: (-r["bytes"], r["name"]))
    builds.sort(key=lambda b: (-b["bytes"], b["path"]))
    return {
        "root": root, "max_bytes": max_bytes, "total_bytes": total.bytes,
        "run_dirs": runs, "build_dirs": builds[:top], "over": [r["name"] for r in runs if r["over"]],
    }


def gib(n):
    return f"{n / GIB:8.2f} GiB"


def render(report):
    lines = [f"runs root: {report['root']} (limit {report['max_bytes'] / GIB:g} GiB per run dir)"]
    for run in report["run_dirs"]:
        lines.append(f"  {gib(run['bytes'])}  {run['name']}{'  OVER' if run['over'] else ''}")
    lines.append(f"total: {gib(report['total_bytes']).strip()} in {len(report['run_dirs'])} run dirs")
    if report["build_dirs"]:
        lines.append("heaviest build dirs:")
        lines.extend(f"  {gib(b['bytes'])}  {b['path']}" for b in report["build_dirs"])
    if report["over"]:
        lines.append(f"over the limit: {', '.join(report['over'])}")
        lines.append("Move build output out of these run dirs before the next round; delete it only with authorization.")
    return "\n".join(lines)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        """argparse's own messages repeat the caller's arguments; print fixed text instead."""
        fail("unknown or missing arguments; run with --help for usage")


def fail(message):
    print(f"run_dir_usage: {message}", file=sys.stderr)
    sys.exit(2)


def parse(argv):
    p = Parser(prog="run_dir_usage", description="Measure run folders; exit 1 when one exceeds --max-gb.")
    p.add_argument("root", help="the directory that holds the run folders")
    p.add_argument("--max-gb", default="1", help="limit per run dir in GiB (default 1)")
    p.add_argument("--top", default="10", help="how many build dirs to list (default 10)")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    a = p.parse_args(argv)
    try:
        a.max_gb = float(a.max_gb)
    except ValueError:
        a.max_gb = math.nan
    if not (math.isfinite(a.max_gb) and a.max_gb > 0):
        fail("--max-gb must be a finite number greater than 0")
    try:
        a.top = int(a.top)
    except ValueError:
        a.top = -1
    if a.top < 0:
        fail("--top must be a whole number, 0 or more")
    return a


def main(argv=None):
    a = parse(argv)
    root = os.path.abspath(a.root)
    try:
        mode = os.lstat(root).st_mode
    except OSError:
        fail("the runs root is not a directory")
    if stat.S_ISLNK(mode):
        fail("the runs root is a symlink; pass the directory it points to")
    if not stat.S_ISDIR(mode):
        fail("the runs root is not a directory")
    try:
        report = measure(root, int(a.max_gb * GIB), a.top)
    except OSError:
        fail("could not read every directory and file under the runs root; the measurement is incomplete")
    print(json.dumps(report, indent=2) if a.json else render(report))
    return 1 if report["over"] else 0


if __name__ == "__main__":
    sys.exit(main())
