#!/usr/bin/env python3
"""Fails unless the arch-skills version is higher than the version at a base commit.

Usage: python3 scripts/check_arch_skills_version.py <base commit>

scripts/verify.sh runs this when the change touches the hooks.json, a hook or a skill of arch-skills. The base is
the tip of the base branch, not the merge base, so a run that starts after another pull request took the same number
fails. GitHub does not start that run by itself: run the checks again before you merge.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = [f"plugins/arch-skills/.{host}-plugin/plugin.json" for host in ("claude", "codex", "antigravity")]
# Git sets these for its own hooks, where they would point the check at another repository than this one.
GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
ADVICE = "Set the same higher version in these files:\n  " + "\n  ".join(MANIFESTS)


def parse(text, where):
    """The version in a manifest as numbers, so that 0.10.0 is higher than 0.9.0."""
    try:
        version = json.loads(text)["version"]
        if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            return tuple(int(part) for part in version.split("."))
    except (ValueError, KeyError, TypeError):
        pass
    sys.exit(f"{where} has no version of the form 1.2.3.")


def show(version):
    return ".".join(map(str, version))


def at_base(commit, path):
    env = {name: value for name, value in os.environ.items() if name not in GIT_ENV_DROP}
    result = subprocess.run(["git", "-C", str(ROOT), "show", f"{commit}:{path}"], env=env, capture_output=True)
    if result.returncode != 0:
        sys.exit(f"{path} can't be read at the base commit.")
    return parse(result.stdout, f"{path} at the base commit")


def here(path):
    try:
        text = (ROOT / path).read_bytes()
    except OSError:
        sys.exit(f"{path} can't be read.")
    return parse(text, path)


def main():
    if len(sys.argv) != 2:
        sys.exit("Usage: python3 scripts/check_arch_skills_version.py <base commit>")
    current = [here(path) for path in MANIFESTS]
    base = max(at_base(sys.argv[1], path) for path in MANIFESTS)
    if len(set(current)) != 1:
        found = "\n".join(f"  {show(version)}  {path}" for version, path in zip(current, MANIFESTS))
        sys.exit(f"The arch-skills manifests hold different versions:\n{found}\n{ADVICE}")
    if current[0] <= base:
        sys.exit(
            "The change touches the hooks.json, a hook or a skill of arch-skills, but "
            f"the arch-skills version is {show(current[0])} and the base branch already has {show(base)}.\n{ADVICE}"
        )
    print(f"arch-skills {show(current[0])} is higher than {show(base)} on the base branch.")


if __name__ == "__main__":
    main()
