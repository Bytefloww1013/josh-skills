#!/usr/bin/env python3
"""Print, as JSON, what the byte-docs-review finder needs: the docs to review and the code each describes.

Usage: python3 review_bundle.py [--repo DIR] (--all | --base [REF] | --pr [N]) [--folder PATH] [--exclude GLOB ...]

Scope (exactly one):
  --all          every doc in the repo.
  --base [REF]   the docs a change touches: files changed since the merge-base with REF (default origin/main, else
                 main), committed or not, untracked files included.
  --pr [N]       the docs PR N touches (no number: the current branch's PR), from `gh pr view`. The docs are read from
                 the working tree, so check the PR's branch out first.
A doc is in a change's bundle when the change edits it or changes a file it describes.

A doc is a tracked markdown file outside copied skills, build output and vendored folders (`docs_common.NOT_DOCS`),
minus `--exclude` globs; `--folder` keeps only the docs under one folder. The files a doc describes are those its
front-matter `sources` list matches (paths, folders or globs) and, for every doc, the repo files its text names in
backticks or links.

Each doc comes with its header, `text` numbered as `<line>\\t<text>`, `source_files`, `changed_sources`, and `changes`:
the last commits (at most 5) that changed one of its source files since the doc's own last commit, each with the PR its
subject names. The bundle also lists `judgment_rules` (every `[judgment]` line in the docs, as `<file>:<line>: <text>`)
and `conventions` (the repo's files that say how docs are written, when present).

Output: the bundle on stdout; on stderr, one line with the doc count. Exit 0, 1 when git or gh fails, 2 on bad usage.
Needs: python3, git; gh for --pr.
"""
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

# Run from an installed skill folder: write no __pycache__ into the target repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from docs_common import Parser, doc_files, front_matter, git, read_in_repo, repo_root, tracked_files  # noqa: E402

NAME = "review_bundle"
CONVENTIONS = (
    "AGENTS.md",
    "CLAUDE.md",
    "docs/README.md",
    "docs/directives/writing-docs.md",
    ".byte-stack/references/byte-docs-review/criteria.md",
)
GLOB = re.compile(r"[*?\[]")
NAMED = re.compile(r"`([^`\s]+)`|\]\(([^)\s]+)\)")


def matches(source, file):
    """Whether a header `sources` entry (a path, a folder or a glob) covers repo path `file`."""
    source = source.strip()
    if source.startswith("./"):
        source = source[2:]
    if not source:
        return False
    if GLOB.search(source):
        return fnmatch.fnmatch(file, source)
    return file == source or file.startswith(source.rstrip("/") + "/")


def normalized(path: str) -> str:
    """Resolve `.` and `..` in a repo-relative path without touching the disk."""
    parts: list[str] = []
    for part in Path(path).as_posix().split("/"):
        if part == "..":
            if parts:
                parts.pop()
        elif part not in ("", "."):
            parts.append(part)
    return "/".join(parts)


def named_files(doc, text, files):
    """The repo files a doc's text names in backticks or link targets, relative to the repo root or the doc's folder."""
    found = set()
    folder = Path(doc).parent
    for m in NAMED.finditer(text):
        raw = (m.group(1) or m.group(2)).split("#")[0]
        raw = re.sub(r":\d+(-\d+)?$", "", raw)
        if not raw or "://" in raw:
            continue
        for candidate in (raw.lstrip("/"), str((folder / raw).as_posix())):
            norm = normalized(candidate)
            if norm in files:
                found.add(norm)
            elif norm and any(f.startswith(norm + "/") for f in files):
                found.add(norm + "/")
    found.discard(doc)
    return sorted(found)


def numbered(text):
    return "\n".join(f"{i}\t{line}" for i, line in enumerate(text.split("\n"), 1))


def parse_log(log):
    commits = []
    for entry in log.split("\x1e"):
        lines = [line for line in entry.split("\n") if line]
        if not lines:
            continue
        sha, _, subject = lines[0].partition("\t")
        commits.append((sha, subject, set(lines[1:])))
    return commits


def doc_changes(commits, doc, source_files, sources, limit=5):
    changes = []
    for sha, subject, files in commits:
        if len(changes) == limit or doc in files:
            break
        if not any(f in source_files or any(matches(s, f) for s in sources) for f in files):
            continue
        change = {"commit": sha[:7], "subject": subject}
        pr = re.search(r"\(#(\d+)\)$", subject)
        if pr:
            change["pr"] = int(pr.group(1))
        changes.append(change)
    return changes


def default_base(root):
    for ref in ("origin/main", "main", "origin/master", "master"):
        if git(root, "rev-parse", "--verify", "--quiet", ref) is not None:
            return ref
    return None


def changed_since(root, base):
    mb = git(root, "merge-base", base, "HEAD")
    if mb is None:
        return None
    diff = git(root, "diff", "--name-only", mb.strip())
    untracked = git(root, "ls-files", "--others", "--exclude-standard")
    if diff is None or untracked is None:
        return None
    return sorted({f for f in (diff + untracked).split("\n") if f})


def pr_change(root, number):
    args = ["gh", "pr", "view", *([str(number)] if number else []), "--json", "number,files,baseRefName"]
    try:
        out = subprocess.run(args, cwd=root, capture_output=True, text=True, check=True)
        data = json.loads(out.stdout)
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
        return None
    return data["number"], data["baseRefName"], sorted(f["path"] for f in data.get("files", []))


def main(argv=None):
    parser = Parser(prog=NAME, description=__doc__.split("\n")[0])
    parser.add_argument("--repo", default=".")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--base", nargs="?", const="", default=None)
    scope.add_argument("--pr", nargs="?", const=0, type=int, default=None)
    parser.add_argument("--folder", default=None)
    parser.add_argument("--exclude", action="append", default=[])
    args = parser.parse_args(argv)
    root = repo_root(args.repo)
    files = tracked_files(root)
    fileset = set(files)
    bundle = {"scope": "all" if args.all else ("pr" if args.pr is not None else "base")}

    changed = None
    if args.pr is not None:
        pr = pr_change(root, args.pr)
        if pr is None:
            print(f"{NAME}: gh could not read the PR (is gh logged in, and does the branch have one?)", file=sys.stderr)
            return 1
        bundle["pr"], bundle["base"], changed = pr
    elif args.base is not None:
        base = args.base or default_base(root)
        changed = changed_since(root, base) if base else None
        if changed is None:
            print(f"{NAME}: git could not diff against the base ref", file=sys.stderr)
            return 1
        bundle["base"] = base
    if changed is not None:
        bundle["changed"] = changed
    changed_set = set(changed or [])

    folder = (args.folder or ".").strip().rstrip("/")
    under = "" if folder in ("", ".") else folder + "/"
    log = git(root, "log", "--format=%x1e%H%x09%s", "--name-only", "-n", "3000") or ""
    commits = parse_log(log)

    docs = []
    for doc in doc_files(root, args.exclude):
        if not doc.startswith(under):
            continue
        text = read_in_repo(root, doc)
        if text is None:
            continue
        header = front_matter(text)
        sources = header.get("sources") if isinstance(header.get("sources"), list) else []
        # A named folder stays one entry (`scripts/`); a header source expands to the files it matches.
        described = set(named_files(doc, text, fileset)) | set(sources)
        source_files = sorted({f for f in files if any(matches(s, f) for s in sources)} | set(named_files(doc, text, fileset)))
        changed_sources = sorted(f for f in changed_set if any(matches(s, f) for s in described))
        edited = doc in changed_set
        if changed is not None and not edited and not changed_sources:
            continue
        docs.append({
            "doc": doc,
            "description": header.get("description", ""),
            "sources": sources,
            "enforced_by": header.get("enforced-by") if isinstance(header.get("enforced-by"), list) else [],
            "edited": edited,
            "source_files": source_files,
            "changed_sources": changed_sources,
            "changes": doc_changes(commits, doc, set(source_files), sources),
            "text": numbered(text),
        })
    bundle["docs"] = docs

    rules = []
    for doc in doc_files(root, args.exclude):
        lines = (read_in_repo(root, doc) or "").split("\n")
        for n, line in enumerate(lines, 1):
            if "[judgment]" not in line:
                continue
            # A rule is a list item that may wrap: report it from its `- ` line, whole.
            start = n
            while start > 1 and n - start < 8 and not lines[start - 1].lstrip().startswith("- "):
                start -= 1
            if not lines[start - 1].lstrip().startswith("- "):
                start = n
            rule = " ".join(part.strip() for part in lines[start - 1:n])
            rules.append(f"{doc}:{start}: {rule}")
    bundle["judgment_rules"] = rules
    bundle["conventions"] = [c for c in CONVENTIONS if c in fileset] + sorted(
        f for f in files if f.startswith("docs/directives/") and f.endswith(".md") and f not in CONVENTIONS
    )
    print(json.dumps(bundle, indent=2, ensure_ascii=False))
    print(f"{NAME}: {len(docs)} docs in the bundle", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
