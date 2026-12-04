#!/usr/bin/env python3
"""Find the words a glossary says to avoid, where the repo's docs and UI strings still use them.

Usage: python3 glossary_terms.py [--repo DIR] [--glossary PATH ...] [--strict] [--json] [--exclude GLOB ...]

The glossaries default to GLOSSARY.md at the repo root, or, when GLOSSARY-MAP.md exists, every GLOSSARY.md it links to.
Give --glossary (repeatable) to check a draft instead. Each word on a term's `_Avoid_:` list, without its parenthetical
note, is matched as a whole word or phrase, in any case:
  - in the prose of the repo's docs (front matter, fenced code and inline code left out; the glossaries themselves too);
  - in the repo's UI strings (see glossary_names.py), which are reported apart, since they are fixed in code.

Output: per wrong word, its term, its hit count and each hit as `<file>:<line>`; with --json, the same as
{"docs": [...], "ui": [...]} on stdout. Exit 0, or 1 with --strict when any hit is found, 1 when a glossary can't be
read or parsed, 2 on bad usage. Needs: python3, git.
"""
import json
import re
import sys
from pathlib import Path

# Run from an installed skill folder: write no __pycache__ into the target repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from docs_common import Parser, doc_files, prose_lines, read_in_repo, repo_root, tracked_files  # noqa: E402
from glossary_check import parse  # noqa: E402
from glossary_names import ui_strings  # noqa: E402

NAME = "glossary_terms"
MAP_LINK = re.compile(r"\(([^)\s]*GLOSSARY\.md)\)|`([^`\s]*GLOSSARY\.md)`")


def default_glossaries(root):
    gmap = read_in_repo(root, "GLOSSARY-MAP.md")
    if gmap is not None:
        found = []
        for m in MAP_LINK.finditer(gmap):
            rel = (m.group(1) or m.group(2)).lstrip("./")
            if read_in_repo(root, rel) is not None and rel not in found:
                found.append(rel)
        if found:
            return [root / f for f in found]
    return [root / "GLOSSARY.md"]


def pattern(word):
    return re.compile(r"(?<![\w-])" + re.escape(word).replace(r"\ ", r"\s+") + r"(?![\w-])", re.IGNORECASE)


def main(argv=None):
    parser = Parser(prog=NAME, description=__doc__.split("\n")[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--glossary", action="append", default=[])
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--exclude", action="append", default=[])
    args = parser.parse_args(argv)
    root = repo_root(args.repo)
    glossaries = [Path(g) for g in args.glossary] or default_glossaries(root)
    words = {}
    for g in glossaries:
        try:
            entries, problems = parse(g.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            print(f"{NAME}: a glossary can't be read", file=sys.stderr)
            return 1
        if problems:
            print(f"{NAME}: a glossary is out of shape; run glossary_check.py on it first", file=sys.stderr)
            return 1
        for e in entries:
            for w in e["avoid"]:
                words.setdefault(w.casefold(), (w, e["term"]))
    skip = {str(g.resolve()) for g in glossaries}
    docs = [d for d in doc_files(root, args.exclude) if str((root / d).resolve()) not in skip and Path(d).name != "GLOSSARY.md"]
    doc_hits = {k: [] for k in words}
    for doc in docs:
        for n, line in prose_lines(read_in_repo(root, doc) or ""):
            for k, (w, _) in words.items():
                if pattern(w).search(line):
                    doc_hits[k].append(f"{doc}:{n}")
    ui_hits = {k: [] for k in words}
    for s in ui_strings(root, tracked_files(root), args.exclude):
        for k, (w, _) in words.items():
            if pattern(w).search(s["text"]):
                ui_hits[k].append(f"{s['file']}:{s['line']}")

    def report(hits):
        return [{"word": words[k][0], "term": words[k][1], "hits": len(v), "at": v} for k, v in hits.items() if v]

    result = {"docs": report(doc_hits), "ui": report(ui_hits)}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        for where, rows in (("docs", result["docs"]), ("UI strings", result["ui"])):
            for r in rows:
                print(f"{where}: \"{r['word']}\" (avoid, for {r['term']}): {r['hits']} hit(s): {', '.join(r['at'][:12])}"
                      + (" …" if r["hits"] > 12 else ""))
        total = sum(r["hits"] for r in result["docs"] + result["ui"])
        print(f"{NAME}: {len(words)} avoid words; {total} hits", file=sys.stderr)
    return 1 if args.strict and (result["docs"] or result["ui"]) else 0


if __name__ == "__main__":
    sys.exit(main())
