#!/usr/bin/env python3
"""Find where a draft doc repeats what the repo's docs already say: shared commands and near-identical sentences.

Usage: python3 overlap_check.py [--repo DIR] [--json] [--exclude GLOB ...] DRAFT.md

DRAFT.md is the draft, kept outside the repo (in the session's scratchpad). It is compared with the repo's docs (tracked
markdown outside copied skills, build output and vendored folders, minus --exclude globs):
  - a command: a line of fenced code, or an inline code span with a space in it, 8 characters or more once spaces are
    squashed, that a doc also holds;
  - a sentence: a prose sentence of 8 words or more whose word set matches a doc sentence's at 80% or more (Jaccard).
Either one means the fact may already have a home: link to it, or add to that doc, instead of writing it twice.

Output: one line per overlap, `<draft line> ~ <file>:<line>  <kind>: <text>`; with --json, a list of
{kind, draft_line, file, line, text, similarity}. Exit 0 (overlaps are a report, not a failure), 1 when the draft can't
be read, 2 on bad usage. Needs: python3, git.
"""
import json
import re
import sys
from pathlib import Path

# Run from an installed skill folder: write no __pycache__ into the target repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from docs_common import Parser, doc_files, prose_lines, read_in_repo, repo_root, squash  # noqa: E402

NAME = "overlap_check"
SIMILAR = 0.8


def commands(text):
    out, fence = [], None
    for n, line in enumerate(text.split("\n"), 1):
        mark = re.match(r"^\s*(```+|~~~+)", line)
        if mark:
            fence = None if fence else mark.group(1)[0]
            continue
        if fence:
            cmd = squash(line).lstrip("$ ").strip()
            if len(cmd) >= 8 and not cmd.startswith("#"):
                out.append((n, cmd))
        else:
            # An inline code span with a space in it reads as a command (`bash scripts/verify.sh`).
            for span in re.findall(r"`([^`]+)`", line):
                cmd = squash(span).lstrip("$ ").strip()
                if len(cmd) >= 8 and " " in cmd:
                    out.append((n, cmd))
    return out


def sentences(text):
    out = []
    for n, line in prose_lines(text):
        for s in re.split(r"(?<=[.!?])\s+", line):
            words = re.findall(r"[a-z0-9][a-z0-9'_-]*", s.lower())
            if len(words) >= 8:
                out.append((n, squash(s), frozenset(words)))
    return out


def main(argv=None):
    parser = Parser(prog=NAME, description=__doc__.split("\n")[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("draft")
    args = parser.parse_args(argv)
    try:
        draft = Path(args.draft).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        print(f"{NAME}: the draft can't be read", file=sys.stderr)
        return 1
    root = repo_root(args.repo)
    draft_path = Path(args.draft).resolve()
    draft_cmds, draft_sents = commands(draft), sentences(draft)
    hits = []
    for doc in doc_files(root, args.exclude):
        if (root / doc).resolve() == draft_path:
            continue
        text = read_in_repo(root, doc) or ""
        doc_cmds = {}
        for n, cmd in commands(text):
            doc_cmds.setdefault(cmd, n)
        for dn, cmd in draft_cmds:
            if cmd in doc_cmds:
                hits.append({"kind": "command", "draft_line": dn, "file": doc, "line": doc_cmds[cmd], "text": cmd, "similarity": 1.0})
        for n, s, words in sentences(text):
            for dn, ds, dwords in draft_sents:
                sim = len(words & dwords) / len(words | dwords)
                if sim >= SIMILAR:
                    hits.append({"kind": "sentence", "draft_line": dn, "file": doc, "line": n, "text": s, "similarity": round(sim, 2)})
    hits.sort(key=lambda h: (h["draft_line"], h["file"], h["line"]))
    if args.json:
        print(json.dumps(hits, indent=2, ensure_ascii=False))
    else:
        for h in hits:
            print(f"{h['draft_line']} ~ {h['file']}:{h['line']}  {h['kind']}: {h['text']}")
        print(f"{NAME}: {len(hits)} overlaps", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
