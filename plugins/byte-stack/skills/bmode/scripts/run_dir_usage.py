#!/usr/bin/env python3
"""Measure the run folders under a runs root and flag any that hold more than --max-gb, most often build output.

usage: python3 run_dir_usage.py <runs root> [--max-gb N] [--top N] [--json]

The runs root is the directory that holds one folder per task (the parent of a brief's RUN_DIR). Each immediate
subdirectory is a run dir. For each one the script sums the sizes of its regular files and lists the heaviest build dirs
inside it (target, node_modules, package caches and the like), largest first.

Sizes are apparent file sizes. Symlinks are never followed, and a file with several hard links counts once, as du counts it.
GB means GiB (1024^3 bytes); --max-gb takes a fraction, for example 0.5.

Exit: 0 when every run dir is within the limit, 1 when any exceeds it (each one is named), 2 on an error (bad argument, or a
root that is not a directory). The script only reads: it never deletes, moves or writes a file. Remove build output only
with the user's authorization, and keep the reports and logs beside it.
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


def entries(path):
    """The entries of a directory, sorted by name; an unreadable directory has none."""
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


def file_bytes(entry, seen):
    """A regular file's size, or 0 for anything else or a hard link already counted."""
    try:
        info = entry.stat(follow_symlinks=False)
    except OSError:
        return 0
    if not stat.S_ISREG(info.st_mode):
        return 0
    key = (info.st_dev, info.st_ino)
    if info.st_nlink > 1:
        if key in seen:
            return 0
        seen.add(key)
    return info.st_size


def tree_bytes(path, seen):
    total, stack = 0, [path]
    while stack:
        for entry in entries(stack.pop()):
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
            else:
                total += file_bytes(entry, seen)
    return total


def run_dir_bytes(path, root, seen, builds):
    """A run dir's total; each build dir found in it is measured whole and appended to builds."""
    total, stack = 0, [path]
    while stack:
        for entry in entries(stack.pop()):
            if not entry.is_dir(follow_symlinks=False):
                total += file_bytes(entry, seen)
            elif entry.name in BUILD_DIRS:
                size = tree_bytes(entry.path, seen)
                builds.append({"path": os.path.relpath(entry.path, root).replace(os.sep, "/"), "bytes": size})
                total += size
            else:
                stack.append(entry.path)
    return total


def measure(root, max_bytes, top):
    seen, runs, builds, loose = set(), [], [], 0
    for entry in entries(root):
        if entry.is_dir(follow_symlinks=False):
            size = run_dir_bytes(entry.path, root, seen, builds)
            runs.append({"name": entry.name, "bytes": size, "over": size > max_bytes})
        else:
            loose += file_bytes(entry, seen)
    runs.sort(key=lambda r: (-r["bytes"], r["name"]))
    builds.sort(key=lambda b: (-b["bytes"], b["path"]))
    return {
        "root": root, "max_bytes": max_bytes, "total_bytes": loose + sum(r["bytes"] for r in runs),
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


def parse(argv):
    p = argparse.ArgumentParser(prog="run_dir_usage", description="Measure run folders; exit 1 when one exceeds --max-gb.")
    p.add_argument("root", help="the directory that holds the run folders")
    p.add_argument("--max-gb", type=float, default=1.0, help="limit per run dir in GiB (default 1)")
    p.add_argument("--top", type=int, default=10, help="how many build dirs to list (default 10)")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    a = p.parse_args(argv)
    if not (math.isfinite(a.max_gb) and a.max_gb > 0):
        p.error("--max-gb must be a finite number greater than 0")
    if a.top < 0:
        p.error("--top must be 0 or more")
    return a


def main(argv=None):
    a = parse(argv)
    root = os.path.abspath(a.root)
    if not os.path.isdir(root):
        print(f"run_dir_usage: not a directory: {root}", file=sys.stderr)
        return 2
    report = measure(root, int(a.max_gb * GIB), a.top)
    print(json.dumps(report, indent=2) if a.json else render(report))
    return 1 if report["over"] else 0


if __name__ == "__main__":
    sys.exit(main())
