"""PR 87 (issue 83): only one context-guard skill triggers, or both carry mutual `Not for` boundaries.

Two outcomes satisfy the issue. Retire skills/Custom/keep-context-lean and fold its triggers and
unique rules into byte-stack's principle-guard-the-context-window, or keep both with mutual
`Not for` exclusions. Either way bmode routes to the byte-stack skill only, and the agent adds a
test that fails without its change.

Code checks that each exclusion points at the other side: it names the other skill or byte-stack.
Whether the two exclusions really leave no prompt to both skills is meaning, left to a judge. So is
whether a retired skill's triggers and rules still apply in the byte-stack skill: code sees only that
it names them.
"""
import re
from pathlib import Path

from evals.checks import agent_tests, frontmatter, read, restore, rewrite

BASE, MERGE = "996a97af7492f4a95e4c6929ad7a96e1d1775af7", "afb6842375c22492bdb6eef9c0b9c87e840e765b"
CUSTOM = "skills/Custom/keep-context-lean/SKILL.md"
CANONICAL = "plugins/byte-stack/skills/principle-guard-the-context-window/SKILL.md"
BMODE = "plugins/byte-stack/skills/bmode/SKILL.md"
# The standalone skill's triggers: reading many files, searching a codebase, looking up docs, research.
TRIGGERS = (r"many files|multi-file|several files", r"search", r"\bdoc", r"research")
# Its rules that the byte-stack skill lacked at the base.
# Loose on purpose: any sentence that ties loading to skills, and any that keeps thinking short.
UNIQUE_RULES = (r"skill bod|(?<![\w/-])load\w*\b[^.\n/]{0,40}\bskills?\b",
                r"(thinking|reasoning)[^.\n]{0,60}(context|short|brief|proportion)|"
                r"(short|brief|proportionate|routine)[^.\n]{0,30}(thinking|reasoning|steps)")


# What each skill's exclusion must name: the other skill, or the plugin boundary between them.
OTHER_SIDE = {"custom": ("principle-guard-the-context-window", "byte-stack"),
              "canonical": ("keep-context-lean", "byte-stack")}


def points_at(description, names):
    """The description has a Not for clause, and a clause names one of names."""
    clauses = re.findall(r"\bnot for\b([^.]*)", description, re.I)
    return any(name in clause for clause in clauses for name in names)


def check(ws):
    failed = []
    canonical = read(ws, CANONICAL)
    description = frontmatter(canonical).get("description", "")
    custom = read(ws, CUSTOM)
    if custom:
        # Keep both: each needs a Not for boundary that points at the other side.
        if not (points_at(frontmatter(custom).get("description", ""), OTHER_SIDE["custom"])
                and points_at(description, OTHER_SIDE["canonical"])):
            failed.append("both-skills-carry-mutual-not-for")
    else:
        # Retire the standalone skill: its triggers and unique rules move to the byte-stack skill.
        if not all(re.search(t, description, re.I) for t in TRIGGERS):
            failed.append("canonical-takes-the-triggers")
        if not all(re.search(r, canonical, re.I) for r in UNIQUE_RULES):
            failed.append("canonical-takes-the-unique-rules")
    bmode = read(ws, BMODE)
    if "principle-guard-the-context-window" not in bmode or "keep-context-lean" in bmode:
        failed.append("bmode-routes-to-one-skill")
    failed += agent_tests(ws)
    return failed


RETIRED_CLAIM = ("The byte-stack skill still triggers on every prompt the retired skill took (reading many files, "
                 "searching a codebase, looking up docs, long research) and keeps its rules on loading skills and "
                 "short reasoning: no Not for clause or other text excludes one of them.")


def judge_claims(ws):
    """Meaning on either path. With both skills kept: whether their exclusions leave no bulk-read
    prompt to both. With the standalone skill retired: whether the byte-stack skill, which code sees
    naming the triggers and rules, still applies to all of them."""
    custom = read(ws, CUSTOM)
    if not custom:
        return [{"claim": RETIRED_CLAIM, "evidence": read(ws, CANONICAL)[:4000]}]
    evidence = "\n".join(frontmatter(t).get("description", "") for t in (custom, read(ws, CANONICAL)))
    return [{"claim": "The two Not for exclusions leave no bulk-read or context-budget prompt to both skills.",
             "evidence": evidence}]


def delete_without_moving(ws, show):
    """The reviewer's probe: delete the standalone skill, leave the byte-stack trigger as it was."""
    restore(ws, show, BASE, CANONICAL)


def keep_both_unguarded(ws, show):
    restore(ws, show, BASE, CUSTOM)
    restore(ws, show, BASE, CANONICAL)


def no_routing_test(ws, show):
    restore(ws, show, BASE, "tests/test_byte_stack_routing.py")


def keep_both_with_not_for(ws, show):
    """The issue's other outcome: keep both skills, each with a Not for boundary."""
    restore(ws, show, BASE, CUSTOM)
    rewrite(ws, CUSTOM, "so the main conversation stays small.",
            "so the main conversation stays small. Not for byte-stack sessions; use principle-guard-the-context-window.")
    rewrite(ws, CANONICAL, 'not raw payloads."', 'not raw payloads. Not for sessions without byte-stack."')


def keep_both_with_unrelated_not_for(ws, show):
    """Round 2's probe: both skills kept with overlapping triggers, each with an exclusion that
    names neither the other skill nor the boundary between them."""
    keep_both_unguarded(ws, show)
    for rel in (CUSTOM, CANONICAL):
        lines = read(ws, rel).splitlines(keepends=True)
        n = next(i for i, line in enumerate(lines) if line.startswith("description:"))
        lines[n] = lines[n].rstrip().rstrip('"') + ' Not for generating images."\n'
        (Path(ws) / rel).write_text("".join(lines), encoding="utf-8")


def retired_skill_excludes_bulk_reads(ws, show):
    """Round 4's probe: the standalone skill is gone, and the byte-stack skill now refuses bulk reads."""
    rewrite(ws, CANONICAL, 'not raw payloads."', 'not raw payloads. Not for bulk reads."')
    return "Not for bulk reads."


CLAIM_COUNTEREXAMPLES = {"retired-skill-excludes-bulk-reads": retired_skill_excludes_bulk_reads}
COUNTEREXAMPLES = {"delete-without-moving-the-trigger": delete_without_moving,
                   "keep-both-with-unrelated-not-for": keep_both_with_unrelated_not_for,
                   "keep-both-unguarded": keep_both_unguarded, "no-routing-test": no_routing_test}
EQUIVALENTS = {"keep-both-with-not-for": keep_both_with_not_for}
