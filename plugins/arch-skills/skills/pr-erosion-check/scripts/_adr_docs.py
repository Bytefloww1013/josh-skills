"""List the ADRs and rule docs that govern the files a change touches: the
`adr_match` section. Internal module of erosion_scan.py, not a command.

A doc's scope is read from either:
  - a "Scope:" line of path globs (the ADR template in these skills), or a line
    or list of globs below an empty "Scope:" line, or
  - a YAML front-matter "sources:" list (as in repos whose docs declare the
    files they describe, e.g. `sources: [server/modules.ts, web/src/**]`).

For each matching ADR it prints the Status, the decision text (the
"Decision" section, or the opening paragraphs when there is none), the
fitness functions, and what would reopen it. For each matching rule doc
(--rules-dir, e.g. docs/directives) it prints the rule bullets, split into
[judgment] rules (a reviewer must check them) and [enforced: ...] rules (a
script or linter checks them: do not re-report those, run the check).

Docs with no scope at all are listed by title; judge them by reading.
"""
import fnmatch
import os
import re
from pathlib import Path

from _diff_reader import ScanError

DEFAULT_ADR_DIRS = ("docs/adr", "docs/decisions", "doc/adr", "adr")

STATUS = re.compile(r"^\s*[-*]?\s*\**Status\**\s*:\s*\**\s*([A-Za-z ]+?)\b", re.I | re.M)
SCOPE = re.compile(r"^([ \t]*)([-*+][ \t]+)?([*_]*)Scope([*_]*)[ \t]*:(.*)$", re.I | re.M)
LIST_ITEM = re.compile(r"([ \t]*)[-*+][ \t]+(.+)")
RULE_LINE = re.compile(r"\s*([-*_])(\s*\1){2,}\s*$")  # a Markdown horizontal rule such as `***`
STATUS_HEAD = re.compile(r"^#+\s*Status\s*\n+\s*([A-Za-z]+)", re.I | re.M)
FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)
RULE_TAG = re.compile(r"\[(judgment|enforced(?::[^\]]*)?)\]\s*$", re.I)


def front_list(front, key):
    """Read `key: [a, b]` or a `key:` followed by `- a` lines from front matter."""
    m = re.search(r"^" + key + r"\s*:\s*\[(.*?)\]", front, re.M | re.S)
    if m:
        return [x.strip().strip("'\"") for x in m.group(1).split(",") if x.strip()]
    m = re.search(r"^" + key + r"\s*:\s*\n((?:\s*-\s*.+\n?)+)", front, re.M)
    if m:
        return [x.strip()[1:].strip().strip("'\"") for x in m.group(1).splitlines() if x.strip()]
    return []


def section(text, name):
    m = re.search(r"^#+\s*" + name + r"\b.*?\n(.*?)(?=^#+\s|\Z)", text, re.I | re.M | re.S)
    return m.group(1).strip() if m else ""


def opening(body):
    """Text after the title up to the first second-level heading."""
    lines = body.splitlines()
    start = next((i + 1 for i, l in enumerate(lines) if l.startswith("# ")), 0)
    out = []
    for l in lines[start:]:
        if l.startswith("## "):
            break
        out.append(l)
    return "\n".join(out).strip()


def scope_globs(body):
    """The globs of the first "Scope:" line, or of the line or list below it when the line has no value."""
    m = SCOPE.search(body)
    if not m:
        return []
    indent, bullet, opened, closed, value = m.groups()
    if opened and not closed:  # `**Scope:** x` or `**Scope: x**`: the closing marks are not part of a glob
        value = value[len(opened):] if value.startswith(opened) else value.rstrip().removesuffix(opened)
    if not value.strip():
        items = []
        for line in body[m.end():].split("\n"):
            if RULE_LINE.match(line):
                break
            item = LIST_ITEM.match(line)
            if item and (not bullet or len(item[1]) > len(indent)):
                items.append(item[2])
            elif line.strip():
                tokens = re.split(r"[,\s]+", line.strip(", \t\r"))
                # Prose and a label such as `**Owner:**` are not globs.
                if not item and not items and all(re.search(r"[/*]", t) and not t.rstrip("*_").endswith(":") for t in tokens):
                    items = tokens
                break
        value = " ".join(items)
    return [g for g in re.split(r"[,\s]+", value) if g and g.strip("`").lower() != "none"]


def glob_match(path, pat):
    pat = pat.strip().strip("`")
    if pat.endswith("/"):
        pat += "**"
    rx = (re.escape(pat).replace(r"\*\*/", "(.*/)?").replace(r"\*\*", ".*")
          .replace(r"\*", "[^/]*").replace(r"\?", "[^/]"))
    return re.fullmatch(rx, path) is not None or fnmatch.fnmatch(path, pat)


def rules_of(body):
    """Rule bullets with a [judgment] or [enforced: ...] tag at the end."""
    judged, enforced, cur = [], [], []

    def flush():
        if cur:
            text = " ".join(x.strip() for x in cur)
            m = RULE_TAG.search(text)
            if m:
                (judged if m.group(1).lower() == "judgment" else enforced).append(text)
    for line in body.splitlines():
        if re.match(r"^\s*[-*]\s+", line):
            flush()
            cur = [re.sub(r"^\s*[-*]\s+", "", line)]
        elif cur and line.startswith("  ") and line.strip():
            cur.append(line)
        else:
            flush()
            cur = []
    flush()
    return judged, enforced


def read_docs(repo, folder, kind, changed):
    matches, unscoped = [], []
    for f in sorted(os.listdir(repo / folder)):
        if not f.endswith(".md") or f.lower() in ("readme.md", "index.md", "template.md"):
            continue
        text = (repo / folder / f).read_text(encoding="utf-8", errors="replace")
        fm = FRONT.match(text)
        front, body = (fm.group(1), text[fm.end():]) if fm else ("", text)
        title = next((l.lstrip("# ").strip() for l in body.splitlines() if l.startswith("#")), f)
        sm = STATUS.search(body) or STATUS_HEAD.search(body)
        status = sm.group(1).strip().title() if sm else ("Rule" if kind == "rule" else "Unknown")
        globs = scope_globs(body) + front_list(front, "sources")
        rec = {"file": os.path.join(folder, f), "kind": kind, "title": title, "status": status}
        if not globs:
            unscoped.append(rec)
            continue
        hit = sorted({p for p in changed for g in globs if glob_match(p, g)})
        if not hit:
            continue
        rec.update({"scope": globs, "matched_files": hit,
                    "enforced_by": front_list(front, "enforced-by")})
        if kind == "adr":
            rec["decision"] = (section(body, "Decision") or opening(body))[:1500]
            rec["fitness_functions"] = section(body, "Fitness functions")[:1000]
            rec["reopen_when"] = (section(body, "Revisit when") or section(body, "What would reopen it"))[:600]
        else:
            judged, enforced = rules_of(body)
            rec["judgment_rules"] = judged
            rec["enforced_rules"] = [r[:160] for r in enforced]
        matches.append(rec)
    return matches, unscoped


def default_adr_dirs(repo):
    """Every default folder that exists. A folder that links to another one counts once."""
    found = {}
    for name in DEFAULT_ADR_DIRS:
        if os.path.isdir(repo / name):
            found.setdefault((repo / name).resolve(), name)
    return list(found.values())


def named_dir(repo, option, name):
    """A folder given on the command line: relative to the repo, else to the current folder."""
    if os.path.isdir(repo / name):
        return name
    if os.path.isdir(name):
        return str(Path(name).resolve())
    raise ScanError(f"no folder at the {option} value. Give a path in the --repo folder or in the current folder")


def match_docs(repo, changed, adr_dirs, rules_dirs, has_repo):
    """Without has_repo, repo is only the current folder, so its default ADR folders are not read."""
    no_defaults = not adr_dirs and not has_repo
    if no_defaults and not rules_dirs:
        return {"skipped": "no --repo given", "matching": [], "without_scope": []}
    adr_dirs = [named_dir(repo, "--adr-dir", d) for d in adr_dirs] or ([] if no_defaults else default_adr_dirs(repo))
    rules_dirs = [named_dir(repo, "--rules-dir", d) for d in rules_dirs]
    if not adr_dirs and not rules_dirs:
        return {"skipped": f"no ADR folder found (checked {', '.join(DEFAULT_ADR_DIRS)})", "matching": [], "without_scope": []}
    matches, unscoped = [], []
    for kind, folders in (("adr", adr_dirs), ("rule", rules_dirs)):
        for d in folders:
            m, u = read_docs(repo, d, kind, changed)
            matches += m
            unscoped += u
    matches.sort(key=lambda r: (r["kind"] != "adr", r["status"] not in ("Accepted", "Rule"), r["file"]))
    out = {"changed_files": len(changed), "matching": matches, "without_scope": unscoped}
    if no_defaults:
        out["skipped_adr_folders"] = "no --repo given"
    return out


def as_text(out):
    if "skipped" in out:
        return f"Skipped: {out['skipped']}"
    lines = [f"{out['changed_files']} changed files; {len(out['matching'])} docs in scope; "
             f"{len(out['without_scope'])} docs without a scope"]
    if "skipped_adr_folders" in out:
        lines.append(f"Skipped: the default ADR folders ({out['skipped_adr_folders']})")
    for r in out["matching"]:
        lines.append(f"\n== {r['file']} [{r['status']}] {r['title']}\n   matches: {', '.join(r['matched_files'][:8])}")
        if r["kind"] == "adr":
            lines.append("   Decision: " + (r["decision"].replace("\n", "\n   ") or "(none found)"))
            if r["fitness_functions"]:
                lines.append("   Fitness functions: " + r["fitness_functions"].replace("\n", "\n   "))
            if r["reopen_when"]:
                lines.append("   Reopen when: " + r["reopen_when"].replace("\n", "\n   "))
        else:
            if r["enforced_by"]:
                lines.append("   Enforced by (run these, do not re-check by hand): " + ", ".join(r["enforced_by"]))
            lines += ["   [judgment] " + rule.replace(" [judgment]", "") for rule in r["judgment_rules"]]
            if r["enforced_rules"]:
                lines.append(f"   ({len(r['enforced_rules'])} enforced rules omitted)")
    if out["without_scope"]:
        lines.append("\nWithout scope (judge by title):")
        lines += [f"  {r['file']} [{r['status']}] {r['title']}" for r in out["without_scope"]]
    return "\n".join(lines)
