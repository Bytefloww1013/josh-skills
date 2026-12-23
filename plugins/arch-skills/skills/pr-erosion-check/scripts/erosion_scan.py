#!/usr/bin/env python3
"""Scan a change for architecture erosion. This is the only command of the scan.
Standard library only.

Reads the diff once, from `git diff <base>...HEAD` or from a saved diff, and
prints three sections (or one JSON object with the same three keys):

  diff_scan     size, and candidate signals: tests, swallow, suppress, todo,
                bypass, abstraction, nesting, clones, hotspots, co-change
  scope_check   linked issues, and the areas that the change touches
  adr_match     the ADRs and rule docs that govern the changed files

Exits non-zero if git fails, if an input can't be read, or if git reports a
changed file that the scan did not find in the diff. Scan findings are
information, not failures.

Usage:
  erosion_scan.py [--repo DIR] [--base main] [--branch NAME] [--issue N]... [--body FILE] [--adr-dir DIR] [--json]
  gh pr diff 41 | erosion_scan.py --diff - --repo DIR --branch NAME --body FILE
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # leave no __pycache__ in the installed skill

import _adr_docs
import _diff_reader
import _diff_signals
import _scope


class Parser(argparse.ArgumentParser):
    def error(self, message):
        """Name the option, but not the value that argparse can put in its message."""
        if not re.fullmatch(r"argument --[a-z-]+: (expected one argument|not allowed with argument --[a-z-]+)", message):
            option = re.match(r"argument (--[a-z-]+): ", message)
            message = f"{option[1]} takes no value" if option else "an argument is not an option of this command"
        super().error(message)


def build_parser():
    ap = Parser(
        prog="erosion_scan.py",
        allow_abbrev=False,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--repo", default=None, metavar="DIR",
                    help="git repository root (default: cwd). With --diff, the folder whose Git history, ADRs and source files are read. "
                         "Without it, --diff skips the checks that need them")
    source = ap.add_mutually_exclusive_group()
    source.add_argument("--base", default="main", metavar="REF", help="base ref for git diff <base>...HEAD (default: main)")
    source.add_argument("--diff", default=None, metavar="FILE",
                        help="saved output of git diff or gh pr diff, or - for stdin")
    ap.add_argument("--branch", default=None, metavar="NAME",
                    help="head branch name (default: current branch; none with --diff)")
    ap.add_argument("--issue", action="append", default=[], metavar="N", help="known issue number (repeatable)")
    ap.add_argument("--body", default=None, metavar="FILE", help="file holding the PR body")
    ap.add_argument("--adr-dir", action="append", default=[], metavar="DIR",
                    help=f"ADR folder (repeatable; default: each of {', '.join(_adr_docs.DEFAULT_ADR_DIRS)} that exists)")
    ap.add_argument("--rules-dir", action="append", default=[], metavar="DIR",
                    help="folder of rule docs with sources: front matter, e.g. docs/directives (repeatable)")
    ap.add_argument("--area", action="append", default=[], metavar="PATTERN",
                    help="how to group files into areas, repeatable: 'modules/*' or 'label=dir'")
    ap.add_argument("--json", action="store_true", help="output one combined JSON object")
    return ap


def read_input(option, name):
    try:
        return sys.stdin.buffer.read() if option == "--diff" and name == "-" else Path(name).read_bytes()
    except OSError as exc:
        raise _diff_reader.ScanError(f"can't read the {option} file: {exc.strerror}")


def run(a):
    repo = Path(a.repo or ".").resolve()
    if not os.path.isdir(repo):
        raise _diff_reader.ScanError("the --repo value is not a folder")
    body = _diff_reader.text_of(read_input("--body", a.body)) if a.body else ""
    unread = []
    saved = a.diff is not None
    if saved:
        branch = a.branch or ""
        files, unread = _diff_reader.read_saved(read_input("--diff", a.diff))
    else:
        _diff_reader.run_git(repo, "rev-parse", "--git-dir", hint=(
            "Check that the --repo folder is a Git repository. Run git status in it to see why Git can't open it"))
        branch = a.branch
        if branch is None:
            branch = _diff_reader.text_of(_diff_reader.run_git(repo, "branch", "--show-current")).strip()
        files = _diff_reader.read_range(repo, a.base)

    paths = sorted({f["path"] for f in files})
    has_repo = bool(a.repo) or not saved  # the current folder may be another project than the one of a saved diff
    no_history = None if not saved else _diff_signals.history_gap(repo) if has_repo else "no --repo given"
    signals = _diff_signals.scan(files, repo if has_repo else None, a.area, no_history)
    if unread:
        signals["unread"] = unread
    return {
        "diff_scan": signals,
        "scope_check": _scope.check_scope(paths, branch, body, a.issue, a.area),
        "adr_match": _adr_docs.match_docs(repo, paths, a.adr_dir, a.rules_dir, has_repo),
    }


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        result = run(a)
    except _diff_reader.ScanError as exc:
        sys.stderr.write(f"erosion_scan: {exc}\n")
        sys.exit(exc.code)
    if a.json:
        print(json.dumps(result, indent=2))
        return
    as_text = {"diff_scan": _diff_signals.as_text, "scope_check": _scope.as_text, "adr_match": _adr_docs.as_text}
    print("\n\n".join(f"== {name}\n" + as_text[name](part).rstrip("\n") for name, part in result.items()))


if __name__ == "__main__":
    main()
