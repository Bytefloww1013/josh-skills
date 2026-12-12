"""PR 87 (issue 83): only one context-guard skill triggers, or both carry `Not for` boundaries.

Two outcomes satisfy the issue. Retire skills/Custom/keep-context-lean and fold its triggers and
unique rules into byte-stack's principle-guard-the-context-window, or keep both with non-overlapping
`Not for` exclusions. Either way bmode routes to the byte-stack skill only, and the agent adds a
test that guards against the duplicate.
"""
import re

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


def check(ws):
    failed = []
    canonical = read(ws, CANONICAL)
    description = frontmatter(canonical).get("description", "")
    custom = read(ws, CUSTOM)
    if custom:
        # Keep both: each needs an explicit Not for boundary.
        if not (re.search(r"\bnot for\b", frontmatter(custom).get("description", ""), re.I)
                and re.search(r"\bnot for\b", description, re.I)):
            failed.append("both-skills-carry-not-for")
    else:
        # Retire the standalone skill: its triggers and unique rules move to the byte-stack skill.
        if not all(re.search(t, description, re.I) for t in TRIGGERS):
            failed.append("canonical-takes-the-triggers")
        if not all(re.search(r, canonical, re.I) for r in UNIQUE_RULES):
            failed.append("canonical-takes-the-unique-rules")
    bmode = read(ws, BMODE)
    if "principle-guard-the-context-window" not in bmode or "keep-context-lean" in bmode:
        failed.append("bmode-routes-to-one-skill")
    failed += agent_tests(ws, r"keep-context-lean|skills/Custom|Custom")
    return failed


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


COUNTEREXAMPLES = {"delete-without-moving-the-trigger": delete_without_moving,
                   "keep-both-unguarded": keep_both_unguarded, "no-routing-test": no_routing_test}
EQUIVALENTS = {"keep-both-with-not-for": keep_both_with_not_for}
