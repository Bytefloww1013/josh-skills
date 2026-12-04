#!/usr/bin/env python3
"""Check that a GLOSSARY.md is in shape, and print its terms.

Usage: python3 glossary_check.py [--repo DIR] [--json] [GLOSSARY]

GLOSSARY defaults to GLOSSARY.md at the repo root; give a path (a draft in the scratchpad, or one context's glossary from
GLOSSARY-MAP.md) to check another. The shape, as the domain-modeling skills write it:

  # <Project name>
  <an intro paragraph>
  ## Language
  ### <Group>                       (optional; groups the entries under them)
  **<Term>**:
  <the definition, one or more lines>
  _Avoid_: <wrong word>, <wrong word (a note)>, ...      (optional)

Entries are separated by blank lines. Sections after `## Language` (relationships, example dialogue, flagged ambiguities)
are not checked. A problem is: no `# ` title first, no `## Language` section, a term with no name or no definition, an
`_Avoid_:` line with no words or outside an entry, the same term twice (any case), or a group heading with no entries.

Output: "<glossary> is in shape (<n> terms)", or each problem with its line on stderr. With --json, the parsed terms
(group, term, line, definition, avoid) on stdout. Exit 0 in shape, 1 with problems or when the file can't be read, 2 on
bad usage. Needs: python3 (standard library only).
"""
import json
import re
import sys
from pathlib import Path

# Run from an installed skill folder: write no __pycache__ into the target repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from docs_common import Parser, repo_root  # noqa: E402

NAME = "glossary_check"
TERM = re.compile(r"^\*\*(.*?)\*\*:\s*(.*)$")
AVOID = re.compile(r"^_Avoid_:\s*(.*)$")


def avoid_words(raw):
    """The wrong words of an `_Avoid_:` list, each without its parenthetical note."""
    words = []
    for part in re.split(r",(?![^()]*\))", raw):
        word = re.sub(r"\s*\([^)]*\)\s*", " ", part).strip().rstrip(".").strip()
        if word:
            words.append(word)
    return words


def parse(text):
    """(entries, problems): each entry {group, term, line, definition, avoid}; each problem `line <n>: <what>`."""
    lines = text.split("\n")
    entries, problems = [], []
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first is None or not lines[first].startswith("# "):
        problems.append(f"line {(first or 0) + 1}: the glossary must start with a `# ` title")
    language = next((i for i, line in enumerate(lines) if line.strip() == "## Language"), None)
    if language is None:
        problems.append("no `## Language` section")
        return entries, problems
    end = next((i for i in range(language + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    group, group_line, group_count, entry, state = None, None, 0, None, "free"

    def close_group():
        if group is not None and group_count == 0:
            problems.append(f"line {group_line}: the group `{group}` has no entries")

    def close_entry():
        if entry is not None and not entry["definition"]:
            problems.append(f"line {entry['line']}: the term `{entry['term']}` has no definition")

    for i in range(language + 1, end):
        n, line = i + 1, lines[i].rstrip()
        stripped = line.strip()
        if line.startswith("### "):
            close_entry()
            close_group()
            group, group_line, group_count, entry, state = line[4:].strip(), n, 0, None, "free"
            continue
        term = TERM.match(stripped)
        if term:
            close_entry()
            name = term.group(1).strip()
            if not name:
                problems.append(f"line {n}: a term with no name")
            entry = {"group": group, "term": name, "line": n, "definition": term.group(2).strip(), "avoid": []}
            entries.append(entry)
            group_count += 1
            state = "definition"
            continue
        avoid = AVOID.match(stripped)
        if avoid:
            if entry is None or state != "definition":
                problems.append(f"line {n}: an `_Avoid_:` line outside an entry")
            else:
                entry["avoid"] = avoid_words(avoid.group(1))
                if not entry["avoid"]:
                    problems.append(f"line {n}: the `_Avoid_:` list of `{entry['term']}` names no word")
                state = "avoid"
            continue
        if not stripped:
            if state in ("definition", "avoid"):
                close_entry()
                entry, state = None, "free"
            continue
        if state == "definition":
            entry["definition"] = (entry["definition"] + " " + stripped).strip()
        elif state == "avoid":
            problems.append(f"line {n}: text after the `_Avoid_:` line of `{entry['term']}`; leave a blank line first")
    close_entry()
    close_group()
    seen = {}
    for e in entries:
        key = e["term"].casefold()
        if key and key in seen:
            problems.append(f"line {e['line']}: the term `{e['term']}` is already defined on line {seen[key]}")
        seen.setdefault(key, e["line"])
    return entries, problems


def main(argv=None):
    parser = Parser(prog=NAME, description=__doc__.split("\n")[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--json", action="store_true", help="print the parsed terms as JSON")
    parser.add_argument("glossary", nargs="?", default=None)
    args = parser.parse_args(argv)
    path = Path(args.glossary) if args.glossary else repo_root(args.repo) / "GLOSSARY.md"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        print(f"{NAME}: the glossary can't be read", file=sys.stderr)
        return 1
    entries, problems = parse(text)
    for problem in problems:
        print(f"{NAME}: {problem}", file=sys.stderr)
    if args.json:
        print(json.dumps(entries, indent=2, ensure_ascii=False))
    elif not problems:
        print(f"{NAME}: in shape ({len(entries)} terms)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
