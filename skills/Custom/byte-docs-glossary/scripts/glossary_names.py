#!/usr/bin/env python3
"""Harvest the names a repo uses, for the glossary drafter: code names, routes, doc headings, bold terms and UI strings.

Usage: python3 glossary_names.py [--repo DIR] [--exclude GLOB ...]

It reads the files git tracks (and untracked files git doesn't ignore), skipping copied skills, build output and vendored
folders (`docs_common.NOT_DOCS`) and `--exclude` globs. It finds:
  - code names: Rust pub struct/enum/trait/type/mod, TypeScript and JavaScript exported class/interface/type/enum/
    function/const, Python classes, Go types, SQL tables;
  - routes: string literals that start with /api/ or /v<n>/;
  - doc names: markdown headings and **bold** phrases in the repo's docs (not in GLOSSARY.md files);
  - UI strings: text between HTML tags, and aria-label, placeholder, title and alt attributes, in .html, .htm, .jsx,
    .tsx, .vue and .svelte files.

Output: {"names": [{name, kind, file, line}], "ui_strings": [{text, file, line}]} as JSON on stdout, each list without
duplicates (the first place a name appears). Exit 0, 2 on bad usage. Needs: python3, git.
"""
import fnmatch
import json
import re
import sys
from pathlib import Path

# Run from an installed skill folder: write no __pycache__ into the target repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from docs_common import NOT_DOCS, Parser, is_doc, prose_lines, read_in_repo, repo_root, tracked_files  # noqa: E402

NAME = "glossary_names"
LIMIT = 5000
CODE = {
    ".rs": [(re.compile(r"^\s*pub(?:\([^)]*\))?\s+(struct|enum|trait|type|mod)\s+([A-Za-z_]\w*)"), None)],
    ".ts": [(re.compile(r"^\s*export\s+(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(class|interface|type|enum|function|const)\s+([A-Za-z_$][\w$]*)"), None)],
    ".py": [(re.compile(r"^class\s+([A-Za-z_]\w*)"), "class")],
    ".go": [(re.compile(r"^type\s+([A-Za-z_]\w*)\s+(struct|interface)"), "type")],
    ".sql": [(re.compile(r"(?i)create\s+(?:virtual\s+)?table\s+(?:if\s+not\s+exists\s+)?[\"`]?(\w+)"), "table")],
}
for ext in (".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts"):
    CODE[ext] = CODE[".ts"]
ROUTE = re.compile(r"""["'`](/(?:api|v\d+)/[^"'`\s]*)["'`]""")
CODE_EXTS = set(CODE) | {".java", ".kt", ".cs", ".rb", ".php", ".swift"}
UI_EXTS = {".html", ".htm", ".jsx", ".tsx", ".vue", ".svelte"}
UI_TEXT = re.compile(r">([^<>{}]*[A-Za-z][^<>{}]*)<")
UI_ATTR = re.compile(r"""\b(?:aria-label|placeholder|title|alt)=["']([^"'{}]*[A-Za-z][^"'{}]*)["']""")
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
BOLD = re.compile(r"\*\*([^*\n]{2,60})\*\*")


def skipped(path, exclude):
    return any(path.startswith(p) or f"/{p}" in f"/{path}" for p in NOT_DOCS) or any(
        fnmatch.fnmatch(path, g) for g in exclude)


def code_names(path, text):
    ext = Path(path).suffix
    for n, line in enumerate(text.split("\n"), 1):
        for pattern, kind in CODE.get(ext, []):
            m = pattern.search(line)
            if m:
                if kind is None:
                    yield m.group(2), m.group(1), n
                elif kind == "type":
                    yield m.group(1), m.group(2), n
                else:
                    yield m.group(1), kind, n
        if ext in CODE_EXTS:
            for m in ROUTE.finditer(line):
                yield m.group(1), "route", n


def doc_names(text):
    for n, line in prose_lines(text):
        m = HEADING.match(line)
        if m:
            yield re.sub(r"[`*_]", "", m.group(1)).strip(), "heading", n
        for b in BOLD.finditer(line):
            yield b.group(1).strip().rstrip(":"), "bold", n


def ui_strings(root, files, exclude=()):
    """{text, file, line} for each UI string in the repo's markup files, without duplicates."""
    seen, out = set(), []
    for path in files:
        if Path(path).suffix not in UI_EXTS or skipped(path, exclude):
            continue
        text = read_in_repo(root, path) or ""
        in_script = False
        for n, line in enumerate(text.split("\n"), 1):
            if re.search(r"<(script|style)\b", line) and not re.search(r"</(script|style)>", line):
                in_script = True
            if in_script:
                if re.search(r"</(script|style)>", line):
                    in_script = False
                continue
            for m in list(UI_TEXT.finditer(line)) + list(UI_ATTR.finditer(line)):
                value = re.sub(r"\s+", " ", m.group(1)).strip()
                value = re.sub(r"&amp;", "&", value)
                if len(value) < 2 or len(value) > 120 or value in seen:
                    continue
                seen.add(value)
                out.append({"text": value, "file": path, "line": n})
    return out


def main(argv=None):
    parser = Parser(prog=NAME, description=__doc__.split("\n")[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--exclude", action="append", default=[])
    args = parser.parse_args(argv)
    root = repo_root(args.repo)
    files = tracked_files(root)
    seen, names = set(), []
    for path in files:
        if skipped(path, args.exclude) or len(names) >= LIMIT:
            continue
        if Path(path).suffix in CODE:
            found = code_names(path, read_in_repo(root, path) or "")
        elif is_doc(path, args.exclude) and Path(path).name not in ("GLOSSARY.md", "GLOSSARY-MAP.md"):
            found = doc_names(read_in_repo(root, path) or "")
        else:
            continue
        for name, kind, line in found:
            key = (name, kind)
            if name and key not in seen:
                seen.add(key)
                names.append({"name": name, "kind": kind, "file": path, "line": line})
    print(json.dumps({"names": names[:LIMIT], "ui_strings": ui_strings(root, files, args.exclude)}, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
