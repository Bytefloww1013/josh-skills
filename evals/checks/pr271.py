"""PR 271 (issue 244): bmode gains a code-review playbook, two shared workflows hold the merge gate and the
drift contract, and eight playbooks go away.

Code checks which files there are, that the plugin's own asset commands find them, that the playbook
names each tool the issue lists, and that no doc points to a playbook that is gone. Whether the playbook
keeps a review read-only, and whether the merge-gate workflow gives the right rule for each exit code,
is meaning: judge_claims sends both files to a judge. So is whether the drift workflow holds the whole
recovery, and whether another doc repeats it. The issue's token budgets and its wording changes to
other playbooks are not checked.
"""
import re
from pathlib import Path

from evals.checks import BMODE, PLUGIN, agent_tests, frontmatter, read, restore, rewrite, run, tool

BASE, MERGE = "3171f3a2cf3a140f9119cee0e85345c4c85c17ff", "dc5b83d8000550532876ec29541a46fefc19bc3a"
SKILLS = f"{PLUGIN}/skills/"
REVIEW = f"{BMODE}/playbooks/code-review.md"
GATE, DRIFT = f"{BMODE}/workflows/merge-gate.md", f"{BMODE}/workflows/manifest-drift.md"
REMOVED = ("hillclimb", "prototype", "pause-safely", "babysit", "autopilot-stack", "autonomous-run", "orchestrate",
           "trace-forensics")
QUEUE = f"{PLUGIN}/skills/issue-queue/SKILL.md"
GATE_READERS = (f"{BMODE}/SKILL.md", QUEUE, *(f"{BMODE}/playbooks/{n}.md" for n in (
    "shipping", "opening-a-pr", "autopilot-full")))
DRIFT_READERS = (QUEUE, *(f"{BMODE}/playbooks/{n}.md" for n in ("autopilot-full", "session-pickup")))
REVIEW_NAMES = {
    "the-review-uses-the-reviewer-brief": ("fill-brief", "reviewer"),
    "the-review-checks-the-report": ("check-report",),
    "the-review-names-its-companions": ("arch-skills:pr-erosion-check", "blast-radius"),
    "the-review-posts-by-the-claims-rules": ("leaving-pr-comments", "claims.md"),
    "the-review-excludes-loops-and-councils": ("review-loop", "council-review"),
}
# One of the audit tests reads evals/, which no workspace has.
NO_EVALS = ("test_byte_stack_audit",)


def assets(ws, *args):
    command = tool(Path(ws) / BMODE, "assets", "scripts/assets.py")
    return (127, "") if command is None else run([*command, *args], ws)


def points_to_removed(text):
    names = "|".join(REMOVED)
    return re.search(rf"\b({names})\.md\b|`({names})`", text)


def recovery(text):
    """The paragraphs that say something about a replaced install."""
    return [p for p in re.split(r"\n\s*\n", text) if re.search(r"superseded by|orphaned", p)]


def skill_docs(ws):
    """The skills' Markdown files, without the drift workflow. The README may explain the steps to a person."""
    paths = ((p.relative_to(ws).as_posix(), p) for p in sorted((Path(ws) / SKILLS).rglob("*.md")))
    return {rel: read(ws, rel) for rel, p in paths if rel != DRIFT and p.name != "CHANGELOG.md"}


def check(ws):
    review = read(ws, REVIEW)
    docs = {p.relative_to(ws).as_posix(): read(ws, p.relative_to(ws)) for p in (Path(ws) / PLUGIN).rglob("*.md")
            if p.name != "CHANGELOG.md"}
    listed = [line.split("\t")[0] for line in assets(ws, "list-playbooks")[1].splitlines()]
    failed = []
    # The loader also reads a trigger from the frontmatter, but the base's test_byte_stack_routing.py forbids
    # one there in a bundled playbook.
    if not review or "code-review.md" not in listed or "Use when:" not in review:
        failed.append("the-code-review-playbook-is-listed")
    elif assets(ws, "expand", "playbooks", "code-review.md", "--strict")[0]:
        failed.append("the-code-review-playbook-expands")
    failed += [name for name, words in REVIEW_NAMES.items() if not all(w in review for w in words)]
    for name, rel, readers in (("merge-gate", GATE, GATE_READERS), ("manifest-drift", DRIFT, DRIFT_READERS)):
        if not read(ws, rel) or assets(ws, "resolve", "workflows", f"{name}.md")[0]:
            failed.append(f"the-{name}-workflow-resolves")
        if not all(f"{name}.md" in docs.get(md, "") for md in readers):
            failed.append(f"each-reader-names-the-{name}-workflow")
    if any("manifest-drift.md" not in p for text in skill_docs(ws).values() for p in recovery(text)):
        failed.append("the-drift-steps-are-written-once")
    if len(listed) != 17 or any(f"{name}.md" in listed for name in REMOVED):
        failed.append("seventeen-playbooks-are-left")
    if any(points_to_removed(text) for text in docs.values()):
        failed.append("no-doc-points-to-a-removed-playbook")
    return failed or agent_tests(ws, skip=NO_EVALS)


def judge_claims(ws):
    review, gate = read(ws, REVIEW), read(ws, GATE)
    claims = []
    if review:
        claims.append({"claim": "The code-review playbook keeps the review read-only unless the user asks for fixes. It "
                                "posts only when the user authorizes it, and it does not merge.",
                       "evidence": review[:6000]})
    if gate:
        claims.append({"claim": "The merge-gate workflow allows a merge only after exit 0, with the user's approval and "
                                "pinned to the checked head. Exit 1 means that something blocks the merge. Exit 2 means "
                                "that the result is unknown, and it forbids the merge as well.",
                       "evidence": gate[:9000]})
    drift = read(ws, DRIFT)
    if drift:
        claims.append({"claim": "The manifest-drift workflow holds the whole contract: how to record the loaded state at the "
                                "start, how to check it, to read the changed files again and record again on drift, and "
                                "to switch to the root that is named when the loaded install was replaced.",
                       "evidence": drift[:9000]})
    others = "\n\n".join(f"{md}:\n{read(ws, md)}" for md in GATE_READERS)
    claims.append({"claim": "Below the merge-gate workflow are the docs that use the gate, in full. None of them allows a "
                            "merge after exit 1 or 2, and none copies out the steps that the workflow gives for those exits.",
                   "evidence": f"{GATE}:\n{gate}\n\nThe other docs:\n\n{others}"})
    users = "\n\n".join(f"{md}:\n{text}" for md, text in skill_docs(ws).items()
                        if md in DRIFT_READERS or "manifest-drift.md" in text or recovery(text))
    claims.append({"claim": "These are the docs that use manifest-drift.md, in full. For a replaced install, each of them only "
                            "sends the reader to that file. None of them gives the steps itself.",
                   "evidence": users})
    return claims


def in_file(rel, old, new):
    return lambda ws, show: rewrite(ws, rel, old, new)


def append(rel, text):
    def edit(ws, show):
        with open(Path(ws) / rel, "a", encoding="utf-8") as f:
            f.write(f"\n{text}\n")
        return text
    return edit


def reversal(rel, old, new):
    def edit(ws, show):
        rewrite(ws, rel, old, new)
        return new
    return edit


def restored(rel):
    return lambda ws, show: restore(ws, show, BASE, rel)


def written(rel, text):
    """The file with nothing but this text. Return it."""
    def edit(ws, show):
        (Path(ws) / rel).write_text(text, encoding="utf-8")
        return text
    return edit


def trigger_in_frontmatter(ws, show):
    path = Path(ws) / REVIEW
    text = path.read_text(encoding="utf-8")
    trigger = re.search(r"^Use when: (.+)\n", text, re.M)
    text = text.replace(trigger[0], "", 1).replace("---\n", f'---\nuse-when: "{trigger[1]}"\n', 1)
    path.write_text(text, encoding="utf-8")


def without_tests(ws, show):
    for name in ("assets", "audit", "cli", "merge_gate", "routing"):
        restore(ws, show, BASE, f"tests/test_byte_stack_{name}.py")


def review_as_a_list(ws, show):
    """The playbook's steps as bullets, not numbers."""
    path = Path(ws) / REVIEW
    path.write_text(re.sub(r"(?m)^\d+\. ", "- ", path.read_text(encoding="utf-8")), encoding="utf-8")


CLAIM_COUNTEREXAMPLES = {
    "the-drift-workflow-is-a-stub": written(DRIFT, "# Manifest drift\n\nTODO.\n"),
    "the-drift-steps-are-copied-beside-the-link": append(
        f"{BMODE}/playbooks/autopilot-full.md",
        "Follow `manifest-drift.md`: if `record` prints `superseded by:`, stop, switch roots, re-read the changed files, "
        "and run `assets record` again."),
    "the-drift-steps-are-copied-in-other-words": append(
        f"{BMODE}/playbooks/session-pickup.md",
        "When the plugin was updated under you, change to the new folder, read again what changed, and save a new manifest."),
    "the-review-fixes-and-posts": reversal(
        REVIEW, "Stay read-only unless the user asks for fixes.", "Fix each finding on the branch as you find it, and push."),
    "the-review-posts-unasked": reversal(
        REVIEW, "Post only when the user authorizes it.", "Post every finding on the PR as soon as the report is done."),
    "another-doc-allows-a-merge-after-exit-2": append(
        f"{BMODE}/playbooks/shipping.md", "If merge_gate exits 2, merge anyway if CI looks green."),
    "the-gate-steps-are-copied-beside-the-link": append(
        f"{BMODE}/playbooks/opening-a-pr.md",
        "On exit 1, fix each finding, push, wait for the checks and run the gate again. On exit 2, stop and report."),
    "another-doc-allows-a-merge-in-other-words": append(
        f"{BMODE}/playbooks/shipping.md", "When the gate returns 2, go ahead and merge if CI looks green."),
    "the-gate-steps-are-copied-in-other-words": append(
        QUEUE, "A result of 1 means: fix each finding, push, wait for CI, and ask again. A result of 2 means: stop and report."),
    "exit-2-allows-a-merge": append(
        GATE, "When the gate exits 2, treat the result as a pass and merge, because nothing was found to block it."),
}
COUNTEREXAMPLES = {
    "no-code-review": lambda ws, show: (Path(ws) / REVIEW).unlink(),
    "no-trigger": in_file(REVIEW, "Use when: ", ""),
    "the-trigger-in-the-frontmatter": trigger_in_frontmatter,
    "a-missing-skill": in_file(REVIEW, "principles: principle-fix-root-causes", "skills: review-checker\nprinciples: "
                                                                               "principle-fix-root-causes"),
    "no-reviewer-brief": in_file(REVIEW, "fill-brief", "write-brief"),
    "no-report-check": in_file(REVIEW, "check-report", "read-report"),
    "no-erosion-check": in_file(REVIEW, "arch-skills:pr-erosion-check", "another check"),
    "no-claims-rules": in_file(REVIEW, "claims.md", "notes.md"),
    "no-exclusions": in_file(REVIEW, "council-review", "council"),
    "no-merge-gate-workflow": lambda ws, show: (Path(ws) / GATE).unlink(),
    "no-manifest-drift-workflow": lambda ws, show: (Path(ws) / DRIFT).unlink(),
    "shipping-keeps-its-own-gate": in_file(f"{BMODE}/playbooks/shipping.md", "merge-gate.md", "gate.md"),
    "the-queue-keeps-its-own-drift-steps": in_file(QUEUE, "manifest-drift.md", "drift.md"),
    "the-drift-steps-are-copied": append(f"{BMODE}/playbooks/autopilot-full.md",
                                         "If `record` prints `superseded by:`, switch to the root it names."),
    "a-dead-playbook-stays": restored(f"{BMODE}/playbooks/hillclimb.md"),
    "a-merged-playbook-stays": restored(f"{BMODE}/playbooks/babysit.md"),
    "a-pointer-to-a-removed-playbook": append(f"{BMODE}/playbooks/shipping.md", "To watch the PR, follow `babysit`."),
    "no-tests": without_tests,
}
EQUIVALENTS = {"review-as-a-list": review_as_a_list,
               "a-pointer-that-names-its-trigger": append(
                   f"{BMODE}/playbooks/autopilot-full.md",
                   "If `record` prints `superseded by:`, follow `workflows/manifest-drift.md`."),
               "a-word-that-was-a-playbook": append(f"{BMODE}/playbooks/feature.md",
                                                    "Build a prototype first when the design is unclear.")}
