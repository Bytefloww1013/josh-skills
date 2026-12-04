"""Helpers the byte-docs skills' scripts share. Byte-identical copies live in each byte-docs skill's scripts folder, so
each skill still works when it is installed alone. Standard library only.
"""
import argparse
import fnmatch
import re
import subprocess
import sys
from pathlib import Path

# Folders whose markdown is not the repo's own docs: copied third-party skills, build output, vendored code.
NOT_DOCS = (
    ".claude/skills/",
    ".agents/skills/",
    ".agents/plugins/",
    "node_modules/",
    "target/",
    "dist/",
    "build/",
    "vendor/",
    "handoff/",
    ".hallmark/",
)


class Parser(argparse.ArgumentParser):
    """An argument parser whose error names no argument value, since a value may be anything the caller typed."""

    def error(self, message):
        print(f"{self.prog}: bad arguments; run with --help", file=sys.stderr)
        sys.exit(2)


def squash(text):
    """`text` with each run of whitespace as one space, and no space at the ends."""
    return re.sub(r"\s+", " ", text).strip()


def quote_found(quote, text):
    """Whether `quote` ({"line", "quote"}) is in `text` word for word, starting on its stated line.

    The quote may start part-way through its line and run on over later lines, however the quote itself wraps.
    An empty quote is found nowhere, since every line would hold it.
    """
    wanted = squash(quote.get("quote", ""))
    line = quote.get("line")
    if not wanted or not isinstance(line, int) or isinstance(line, bool) or line < 1:
        return False
    lines = text.split("\n")
    if line > len(lines):
        return False
    start = len(squash(lines[line - 1]))
    window = ""
    i = line - 1
    while i < len(lines) and len(window) < start + 1 + len(wanted):
        window = squash(window + "\n" + lines[i])
        i += 1
    at = window.find(wanted)
    return 0 <= at < start


def git(root, *args):
    """The stdout of `git <args>` in `root`, or None when git fails."""
    try:
        out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return out.stdout


def repo_root(start):
    """The git top level above `start`, or `start` itself outside git."""
    top = git(start, "rev-parse", "--show-toplevel")
    return Path(top.strip()).resolve() if top else Path(start).resolve()


def read_in_repo(root, file):
    """The text of repo path `file`, or None when it is missing, absolute, outside the repo or not a regular file."""
    if not isinstance(file, str) or not file or "\0" in file:
        return None
    rel = Path(file)
    if rel.is_absolute() or rel.drive:
        return None
    try:
        target = (root / rel).resolve()
    except (OSError, RuntimeError):
        return None
    if target != root and root not in target.parents:
        return None
    if not target.is_file():
        return None
    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def tracked_files(root):
    """Every file git tracks or would track (untracked but not ignored), as repo paths; every file outside git."""
    out = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if out is None:
        return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and ".git" not in p.parts)
    return sorted({f for f in out.split("\0") if f and (root / f).is_file()})


def is_doc(path, exclude=()):
    """Whether repo path `path` is one of the repo's own markdown docs."""
    if not path.endswith(".md"):
        return False
    if any(path.startswith(prefix) or f"/{prefix}" in f"/{path}" for prefix in NOT_DOCS):
        return False
    return not any(fnmatch.fnmatch(path, pattern) for pattern in exclude)


def doc_files(root, exclude=()):
    return [f for f in tracked_files(root) if is_doc(f, exclude)]


def prose_lines(text):
    """(line number, text) for each line of a markdown doc outside its front matter and fenced code, inline code blanked."""
    lines = text.split("\n")
    i = 0
    if lines and lines[0].strip() == "---":
        for j in range(1, len(lines)):
            if lines[j].strip() == "---":
                i = j + 1
                break
    fence = None
    for n in range(i, len(lines)):
        line = lines[n]
        mark = re.match(r"^\s*(```+|~~~+)", line)
        if mark:
            if fence is None:
                fence = mark.group(1)[0] * 3
            elif mark.group(1).startswith(fence):
                fence = None
            continue
        if fence is None:
            yield n + 1, re.sub(r"`[^`]*`", lambda m: " " * len(m.group(0)), line)


def front_matter(text):
    """The `key: value` pairs of a doc's leading `---` block; a `[a, b]` value becomes a list."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    header = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return header
        m = re.match(r"^([A-Za-z][\w-]*):\s*(.*)$", line)
        if not m:
            continue
        value = m.group(2).strip()
        if value.startswith("[") and value.endswith("]"):
            value = [v.strip().strip("'\"") for v in value[1:-1].split(",") if v.strip()]
        header[m.group(1)] = value
    return {}
