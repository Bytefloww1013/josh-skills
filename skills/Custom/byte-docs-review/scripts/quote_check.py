#!/usr/bin/env python3
"""Keep only the findings whose quotes are found word for word in the repo.

Usage: python3 quote_check.py [--repo DIR] FINDINGS.json

FINDINGS.json holds a list, or an object with a `findings` or `candidates` list. Each item is one of:
  - a docs-review finding: `doc` and `code`, each {"file", "line", "quote"}; both must be found;
  - a glossary entry or audit finding: `evidence`, a non-empty list of {"file", "line", "quote"}; every one must be found.
A quote is found when its text, spaces and line breaks aside, is in its file starting on its stated line, and may run on
over as many lines as it needs. `file` is a path inside the repo; an absolute path, a path that leaves the repo and a
symlink that points out of it are never read.

Output: the kept items as JSON on stdout. On stderr, how many were kept and, for each dropped one, its index in the input
and the reason. Exit 0 when the file was read (whatever was dropped), 1 when it can't be read or isn't JSON, 2 on bad usage.
Needs: python3 (standard library only).
"""
import json
import sys
from pathlib import Path

# Run from an installed skill folder: write no __pycache__ into the target repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from docs_common import Parser, quote_found, read_in_repo, repo_root  # noqa: E402

NAME = "quote_check"


def is_quote(value):
    return (
        isinstance(value, dict)
        and isinstance(value.get("file"), str)
        and isinstance(value.get("quote"), str)
        and isinstance(value.get("line"), int)
        and not isinstance(value.get("line"), bool)
    )


def check_item(item, read):
    """None when every quote of `item` is found, else the reason it is dropped."""
    if not isinstance(item, dict):
        return "malformed"

    def found(q):
        text = read(q["file"])
        return text is not None and quote_found(q, text)

    if "evidence" in item:
        evidence = item["evidence"]
        if not isinstance(evidence, list) or not evidence or not all(is_quote(q) for q in evidence):
            return "malformed"
        return None if all(found(q) for q in evidence) else "evidence quote not found"
    if not is_quote(item.get("doc")) or not is_quote(item.get("code")):
        return "malformed"
    if not found(item["doc"]):
        return "doc quote not found"
    if not found(item["code"]):
        return "code quote not found"
    return None


def read_items(text):
    data = json.loads(text)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("findings", "candidates"):
            if isinstance(data.get(key), list):
                return data[key]
    raise ValueError("no list")


def main(argv=None):
    parser = Parser(prog=NAME, description=__doc__.split("\n")[0])
    parser.add_argument("--repo", default=".", help="a folder inside the repo the quotes cite (default: here)")
    parser.add_argument("findings", help="the findings or candidates JSON file")
    args = parser.parse_args(argv)
    try:
        items = read_items(Path(args.findings).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        print(f"{NAME}: the findings file can't be read", file=sys.stderr)
        return 1
    except ValueError:
        print(f"{NAME}: the findings file is not a JSON list, or an object with a findings or candidates list", file=sys.stderr)
        return 1
    root = repo_root(args.repo)
    cache = {}

    def read(file):
        if file not in cache:
            cache[file] = read_in_repo(root, file)
        return cache[file]

    kept, dropped = [], []
    for index, item in enumerate(items):
        reason = check_item(item, read)
        if reason:
            dropped.append((index, reason))
        else:
            kept.append(item)
    print(json.dumps(kept, indent=2, ensure_ascii=False))
    counts = {}
    for _, reason in dropped:
        counts[reason] = counts.get(reason, 0) + 1
    why = ", ".join(f"{n} {reason}" for reason, n in counts.items())
    print(f"{NAME}: kept {len(kept)} of {len(items)}; dropped {len(dropped)}" + (f" ({why})" if why else ""), file=sys.stderr)
    for index, reason in dropped:
        print(f"  dropped item {index}: {reason}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
