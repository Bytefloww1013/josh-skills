#!/usr/bin/env python3
"""Check a delegate's report against its role's template.

Usage: check-report.py <template> <report.md>
       check-report.py --summary <report.md>

<template> is any brief beside this script but shared-rules (see fill-brief.py). Reads the
required headings and the allowed status or verdict values from the template's report block, so
the template stays the one source. Fails when the report misses a heading, has no status or
verdict line, gives a value the template doesn't allow, or names no `path:line` place where one
is needed. For docs-review-refuter it also reads the JSON verdict list: each entry needs an index,
`upheld` or `refuted`, and evidence with a `path:line`. For claims-refuter it reads the same list
through check_claims.py (the same validator the claims gate uses): each entry needs its index, the claim's digest, evidence and an `upheld`
verdict; a missing or `refuted` verdict fails, since that claim can't be posted. When the template's report has a
`## Summary` heading, the report needs an exact `## Summary` line outside a code fence, and its
block (up to the next `## ` heading) 1 to 12 lines from its first non-blank line to its last,
blank lines between them included. When the template's report has a `Principles` heading (the
implementor's), each `principle-*` slug cited under it must name a skill installed beside bmode; a
section with no slug, such as `None.`, passes. A selective install with no `principle-*` skill beside
bmode has nothing to check against, so it skips this check. When the template's `## Summary` has a
`**Memory:**` line (the scout's and implementor's), the report's block needs one too, in one of the
three forms the template gives. Prints one line per problem, then PASS
or FAIL. Exit 0 on PASS, 1 on FAIL.

--summary prints only the report's `## Summary` block (heading included): what a coordinator reads
instead of the whole report. Exit 1, with the reason, when the report has no valid block.
"""
import json, pathlib, re, sys

HERE = pathlib.Path(__file__).resolve().parent
# The trusted resolver is part of this installed skill, even under python -I.
sys.path.insert(0, str(HERE.parents[1] / "scripts"))
sys.dont_write_bytecode = True
from assets import resolve
from check_claims import refuter_problems


def template_text(name):
    _, path = resolve(pathlib.Path.cwd(), "references", f"briefs/{name}.md")
    return path.read_text(encoding="utf-8")


ROLES = sorted(f.stem for f in HERE.glob("*.md") if f.name != "shared-rules.md")
SKILLS = HERE.parents[2]  # the skills directory this bmode is installed in, wherever the host keeps it
SLUG = re.compile(r"(?<![\w-])principle-[a-z0-9]+(?:-[a-z0-9]+)*(?![\w-])")
PLACE = re.compile(r"[\w./-]+\.\w+:\d+")
MEMORY = re.compile(r"^[ \t]*[-*] \*\*Memory:\*\*[ \t]*(.*)$", re.M)
MEMORY_VALUE = re.compile(r'searched "[^"]+" in [^:]+: .*\w.*|tools unavailable\b.*|search failed: .*\w.*', re.I)
MEMORY_UNFILLED = re.compile(r"<(query|project|ids used, or no match|reason)>")
SUMMARY_MAX = 12  # lines in a ## Summary block, from its first non-blank line to its last
NO_SUMMARY = "no ## Summary block"


# The handoff guard (plugins/byte-stack/hooks/handoff-guard.py) holds a copy of summary_block: it runs as a lone file in projects
# that commit it, so it can't import this one. tests/test_byte_stack_assets.py checks that the two give the same results.
def summary_block(lines):
    """(first, last): 1-based lines of a report's ## Summary heading and of its block's last non-blank line, or the reason the
    report has no valid block. The heading is an exact `## Summary` line outside a code fence (a filled brief quotes the report
    template, ## Summary included). The block runs to the next `## ` line and must hold 1 to SUMMARY_MAX lines from its first
    non-blank line to its last, blank lines between them included."""
    fence = None
    for i, line in enumerate(lines):
        mark = re.match(r"\s*(`{3,}|~{3,})", line)
        if mark and (fence is None or mark.group(1)[0] == fence[0] and len(mark.group(1)) >= len(fence)):
            fence = None if fence else mark.group(1)
            continue
        if fence is None and re.fullmatch(r"## Summary\s*", line):
            start, end = i + 1, i + 1
            while end < len(lines) and not lines[end].startswith("## "):
                end += 1
            while end > start and not lines[end - 1].strip():
                end -= 1
            while start < end and not lines[start].strip():
                start += 1
            if start == end:
                return "## Summary is empty"
            if end - start > SUMMARY_MAX:
                return f"## Summary has {end - start} lines; the cap is {SUMMARY_MAX}"
            return i + 1, end
    return NO_SUMMARY


def spec(role):
    text = template_text(role)
    block = re.search(r"^````markdown\n(.*?)^````", text, re.M | re.S)
    if block is None:
        sys.exit(f"{role}: template needs a fenced Markdown report")
    headings = re.findall(r"^## (.+)$", block[1], re.M)
    field = re.search(r"^\*\*(Status|Verdict):\*\* (.+)$", block[1], re.M)
    if field is None:
        sys.exit(f"{role}: template report needs a Status or Verdict line")
    label, values = field.groups()
    summary = re.search(r"^## Summary\n(.*?)(?=^## |\Z)", block[1], re.M | re.S)
    wants_memory = summary is not None and MEMORY.search(summary[1]) is not None
    return headings, label, [v.strip() for v in values.split("|")], wants_memory


def verdicts(report):
    """Problems with the refuter's JSON verdict list."""
    block = re.search(r"```json\n(.*?)\n```", report, re.S)
    try:
        entries = json.loads(block.group(1)) if block else None
    except json.JSONDecodeError as e:
        return [f"the verdict list isn't JSON: {e}"]
    if not isinstance(entries, list):
        return ["no ```json verdict list"]
    problems = []
    for n, e in enumerate(entries):
        if not isinstance(e, dict) or e.get("index") != n:
            problems.append(f"entry {n}: index isn't {n}")
        elif e.get("verdict") not in ("upheld", "refuted"):
            problems.append(f"entry {n}: verdict isn't upheld or refuted")
        elif not PLACE.search(str(e.get("evidence", ""))):
            problems.append(f"entry {n}: evidence names no path:line")
    return problems


def principle_problems(report, title):
    """Problems with the principle-* slugs cited under the report's `## <title>` section: each must name an installed
    sibling skill. Only the matched slug is printed, and SLUG allows no character but [a-z0-9-]."""
    installed = {p.parent.name for p in SKILLS.glob("principle-*/SKILL.md")}
    if not installed:  # a selective install: nothing to check the slugs against
        return []
    section = re.search(rf"^## {re.escape(title)}[^\n]*(.*?)(?=^## |\Z)", report, re.M | re.S)
    return [f"## {title}: unknown principle {slug}, no such skill is installed beside bmode"
            for slug in dict.fromkeys(SLUG.findall(section.group(1))) if slug not in installed]


def memory_problems(summary):
    """Problems with the Memory line in the report's Summary block."""
    line = MEMORY.search(summary)
    value = re.sub(r"^`(.*)`$", r"\1", line[1].strip()) if line else ""
    if MEMORY_VALUE.fullmatch(value) and not MEMORY_UNFILLED.search(value):
        return []
    return [('no **Memory:** line in ## Summary' if line is None else 'the **Memory:** line in ## Summary has no valid answer')
            + '; write one line: searched "<query>" in <project>: <ids used, or no match>, or tools unavailable, '
              'or search failed: <reason>']


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--summary":
        lines = pathlib.Path(sys.argv[2]).read_text().splitlines()
        block = summary_block(lines)
        print(f"{sys.argv[2]}: {block}" if isinstance(block, str) else "\n".join(lines[block[0] - 1:block[1]]))
        sys.exit(1 if isinstance(block, str) else 0)
    if len(sys.argv) != 3 or sys.argv[1] not in ROLES or sys.argv[1] in ("-h", "--help"):
        print(__doc__.strip())
        sys.exit(0 if sys.argv[1:2] in (["-h"], ["--help"]) else 2)
    role, report = sys.argv[1], pathlib.Path(sys.argv[2]).read_text()
    headings, label, allowed, wants_memory = spec(role)
    problems = []

    for h in headings:
        title = h.split(",")[0].strip()
        if title == "Summary":
            block = summary_block(report.splitlines())
            if isinstance(block, str):
                problems.append(f"missing heading: ## {h}" if block == NO_SUMMARY else block)
            elif wants_memory:
                problems += memory_problems("\n".join(report.splitlines()[block[0]:block[1]]))
        elif not re.search(rf"^## {re.escape(title)}", report, re.M):
            problems.append(f"missing heading: ## {h}")
        elif re.fullmatch(r"(\d+\. )?Principles", title):
            problems += principle_problems(report, title)

    found = re.search(rf"^\*\*{label}:\*\*\s*(.+)$", report, re.M)
    value = found.group(1).strip() if found else None
    if value is None:
        problems.append(f"no **{label}:** line")
    elif value not in allowed:
        problems.append(f"{label} is '{value}', not one of {', '.join(allowed)}")

    if role == "docs-review-refuter":
        problems += verdicts(report)
    if role == "claims-refuter":
        problems += refuter_problems(report)
    needs_place = {
        "scout": True,
        "reviewer": "No findings." not in report and value != "PASS",
        "implementor": value == "DONE",
        "gen-issue-decider": value == "COMPLETE",
    }.get(role, False)  # the finder's places are in its findings file; the refuter's are checked above
    if needs_place and not PLACE.search(report):
        problems.append("no path:line place anywhere in the report")

    for p in problems:
        print(f"- {p}")
    print("FAIL" if problems else "PASS")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
