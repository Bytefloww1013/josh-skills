"""Gather what a PR says it is for and what it actually touches, so the
reviewer can judge scope against the linked issue(s): the `scope_check` section.
Internal module of erosion_scan.py, not a command.

It does not judge. It finds:
  - linked issues: from the branch name (issue123, 123-fix-x, fix/123) and
    from closing keywords in the PR body (Closes #12, fixes owner/repo#12),
    plus other #N mentions;
  - the areas the change touches (same --area patterns as diff_scan),
    each with its files, split into code, tests, docs and incidental
    (lockfiles, generated files, migration snapshots);
  - the commands to read each linked issue.

Size is reported as information only. There is no size limit.
"""
import re

from _diff_reader import area_of

CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+((?:[\w.-]+/[\w.-]+)?#\d+)", re.I)
MENTION = re.compile(r"(?<![\w/])((?:[\w.-]+/[\w.-]+)?#\d+)\b")
BRANCH_ISSUE = [re.compile(r"issue[-_]?(\d+)", re.I), re.compile(r"(?:^|/)(\d+)(?:[-_]|$)"),
                re.compile(r"[-_/](?:gh|issue|iss)[-_]?(\d+)", re.I)]
INCIDENTAL = re.compile(r"(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|poetry\.lock|uv\.lock|"
                        r"Cargo\.lock|go\.sum|\.gen\.[cm]?[jt]sx?$|\.generated\.|(^|/)migrations/meta/|"
                        r"\.snap$|CHANGELOG\.md$)")
TEST = re.compile(r"(^|/)(tests?|__tests__|spec|testing)/|\.(test|spec)\.[a-z]+$|_test\.(go|py)$|(^|/)test_[^/]+\.py$")
DOC = re.compile(r"\.(md|mdx|rst|txt)$|(^|/)docs?/")


def kind_of(path):
    if INCIDENTAL.search(path):
        return "incidental"
    if TEST.search(path):
        return "tests"
    if DOC.search(path):
        return "docs"
    return "code"


def check_scope(paths, branch, body, issues, patterns):
    from_branch = []
    for rx in BRANCH_ISSUE:
        m = rx.search(branch)
        if m:
            from_branch.append("#" + m.group(1))
            break
    closing = sorted(set(CLOSING.findall(body)), key=lambda x: int(x.split("#")[1]))
    mentions = sorted(set(MENTION.findall(body)) - set(closing), key=lambda x: int(x.split("#")[1]))
    linked = []
    for x in from_branch + closing + ["#" + i.lstrip("#") for i in issues]:
        if x not in linked:
            linked.append(x)

    areas = {}
    for p in paths:
        k = kind_of(p)
        ar = "(incidental)" if k == "incidental" else area_of(p, patterns)
        areas.setdefault(ar, {"code": [], "tests": [], "docs": [], "incidental": []})[k].append(p)
    code_areas = sorted(x for x, v in areas.items() if v["code"])

    notes = []
    if not linked:
        notes.append("No linked issue found in the branch name or the PR body. Ask what the PR is for, "
                     "or judge scope from the PR title and description.")
    if len(linked) > 1:
        notes.append(f"{len(linked)} issues linked. Check that they are related (same feature, same module, "
                     "or one blocks the other). Unrelated issues in one PR is a scope finding.")
    if len(code_areas) > 1:
        notes.append(f"Code changes in {len(code_areas)} areas: {', '.join(code_areas)}. "
                     "For each area, find the sentence in the issue that needs it.")
    commands = [f"gh issue view {x.split('#')[1]}" + (f" -R {x.split('#')[0]}" if "/" in x else "")
                + " --json number,title,body,labels" for x in linked]
    return {"branch": branch, "linked_issues": linked, "from_branch": from_branch, "closing_in_body": closing,
            "mentioned_in_body": mentions, "files": len(paths), "code_areas": code_areas, "areas": areas,
            "read_issues_with": commands, "notes": notes}


def as_text(r):
    out = [f"Branch: {r['branch'] or '(not given)'}",
           f"Linked issues: {', '.join(r['linked_issues']) or 'none'}"
           + (f"  (other mentions: {', '.join(r['mentioned_in_body'])})" if r["mentioned_in_body"] else ""),
           f"{r['files']} files; code in {len(r['code_areas'])} area(s)\n"]
    for ar, v in sorted(r["areas"].items()):
        counts = ", ".join(f"{k} {len(v[k])}" for k in ("code", "tests", "docs", "incidental") if v[k])
        out.append(f"  {ar}: {counts}")
        listed = v["code"] + v["tests"] + v["docs"]
        out += [f"      {p}" for p in listed[:6]]
        if len(listed) > 6:
            out.append(f"      ... and {len(listed) - 6} more")
    if r["read_issues_with"]:
        out.append("\nRead the issues:")
        out += [f"  {c}" for c in r["read_issues_with"]]
    out += [f"\nNote: {n}" for n in r["notes"]]
    return "\n".join(out)
