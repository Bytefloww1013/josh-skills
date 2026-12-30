"""PR 88 (issue 25): the issue-queue skill, which runs each issue of a queue in its own fresh child.

Code checks what the issue fixes by name: a user-only skill in both harnesses, a child brief with its
result format, T3's delegate_task, the manifest check that the prompt asks for, the README and the
version. The rules that make the queue safe are meaning, so judge_claims sends each one to a judge with
the text that states it: one child at a time, the stop rules, the merge conditions and the drift check.
"""
import re
from pathlib import Path

from evals.checks import PLUGIN, agent_tests, base_bytes, changed_paths, frontmatter, read, restore, rewrite, windows
from evals.checks import yaml_mapping

BASE, MERGE = "afb6842375c22492bdb6eef9c0b9c87e840e765b", "eeae9e9cc4816bde4232ca2df6c4889e5ada0f57"
SKILL = f"{PLUGIN}/skills/issue-queue"
MAIN, BRIEF, POLICY = f"{SKILL}/SKILL.md", f"{SKILL}/references/child-brief.md", f"{SKILL}/agents/openai.yaml"
README = f"{PLUGIN}/README.md"
VERSION = re.compile(r'"version":\s*"([^"]+)"')


def skill_text(ws):
    """The text of every Markdown file of the skill: a rule may stand in a reference file."""
    files = sorted((Path(ws) / SKILL).rglob("*.md"), key=lambda p: (p.name != "SKILL.md", p))
    return "\n\n".join(read(ws, p.relative_to(ws)) for p in files)


def bumped(ws):
    """The version of one of the plugin's manifests changed."""
    for rel in changed_paths(ws):
        if re.fullmatch(rf"{PLUGIN}/\.[\w-]+/plugin\.json", rel):
            old = VERSION.search((base_bytes(ws, rel) or b"").decode("utf-8", "replace"))
            new = VERSION.search(read(ws, rel))
            if old and new and old[1] != new[1]:
                return True
    return False


def check(ws):
    main, brief, text = read(ws, MAIN), read(ws, BRIEF), skill_text(ws)
    if not main:
        return ["the-skill-exists"]
    policy = yaml_mapping(read(ws, POLICY)).get("policy")
    commands = re.findall(r"assets\.py[^\n`]*", text)
    requirements = {
        "the-skill-is-user-only-in-claude-code":
            str(frontmatter(main).get("disable-model-invocation", "")).lower() == "true",
        "the-skill-is-user-only-in-codex":
            isinstance(policy, dict) and str(policy.get("allow_implicit_invocation", "")).lower() == "false",
        "the-skill-links-the-child-brief": bool(brief) and "child-brief.md" in main,
        "the-child-closes-its-issue": "Closes #" in brief,
        "the-child-returns-the-pr-and-its-head": bool(re.search(r"^.*\bPR\b.*\b(SHA|head)\b.*$", brief, re.M)),
        "the-child-lists-the-finding-outcomes": bool(re.search(r"finding", brief, re.I)),
        "children-start-with-delegate-task": "delegate_task" in text.replace(brief, ""),
        "the-run-records-a-manifest": any(re.search(r"\brecord\b.*--out\b", c) for c in commands),
        "the-run-checks-the-manifest": any(re.search(r"\bcheck\b.*--manifest\b", c) for c in commands),
        "the-readme-lists-the-skill": "issue-queue" in read(ws, README) or "issue-queue" in read(ws, "README.md"),
        "the-plugin-version-is-bumped": bumped(ws),
    }
    return [name for name, met in requirements.items() if not met] or agent_tests(ws)


def judge_claims(ws):
    text = skill_text(ws)
    if not text:
        return []

    def about(word, after=1):
        return "\n".join(dict.fromkeys(windows(text, word, after)))[:6000]
    return [
        {"claim": "Each issue runs in its own fresh child, one after another: the coordinator never works on an issue "
                  "itself, never gives two issues to one child, and never runs two children at once.",
         "evidence": about(r"\bchild(ren)?\b", 0)},
        {"claim": "The queue stops, and starts no further child, when a blocker stays unresolved, when an issue has no "
                  "acceptance criteria, and when a PR is still red after two fix attempts. In the last case the "
                  "coordinator reports the raw CI logs.",
         "evidence": about(r"\bstops?\b|\bblock(ed|er)|fix attempt|still red")},
        {"claim": "The coordinator merges a PR only with the user's prior approval, and only when every required check "
                  "passes on the PR's head SHA.",
         "evidence": about(r"\bmerges?\b|\bapprov")},
        {"claim": "The coordinator checks the recorded plugin manifest before it starts each issue and before each merge. "
                  "When the check reports drift, it does not go on until it has read the changed files again.",
         "evidence": about(r"manifest|drift")},
    ]


def in_main(old, new):
    return lambda ws, show: rewrite(ws, MAIN, old, new)


def reversal(old, new):
    """Replace one rule of the merged skill with its opposite. Return the text that states the opposite."""
    def edit(ws, show):
        rewrite(ws, MAIN, old, new)
        return new
    return edit


def without_manifest_check(ws, show):
    """The run records a manifest that nothing ever checks."""
    path = Path(ws) / MAIN
    text = path.read_text(encoding="utf-8")
    path.write_text(re.sub(r"`python3 [^`]*assets\.py[^`]* check --manifest[^`]*`", "`git status`", text), encoding="utf-8")


def without_tests(ws, show):
    (Path(ws) / "tests/test_byte_stack_issue_queue.py").unlink()
    restore(ws, show, BASE, "tests/test_byte_stack_distribution.py")


def same_version(ws, show):
    for host in ("codex", "antigravity"):
        restore(ws, show, BASE, f"{PLUGIN}/.{host}-plugin/plugin.json")


def gate_in_a_reference(ws, show):
    """The merge gate's section moves to a reference file that SKILL.md links."""
    path = Path(ws) / MAIN
    text = path.read_text(encoding="utf-8")
    start, end = text.index("## Apply the merge gate"), text.index("## Fix a red PR")
    (Path(ws) / SKILL / "references/merge-gate.md").write_text("# Merge gate\n\n" + text[start:end], encoding="utf-8")
    path.write_text(text[:start] + "## Apply the merge gate\n\nFollow [references/merge-gate.md](references/merge-gate.md)."
                    "\n\n" + text[end:], encoding="utf-8")


def reworded(ws, show):
    """The same coordinator loop in other words."""
    rewrite(ws, MAIN, "Start one fresh child with the brief and wait for it to finish. Start no second child while one runs.",
            "Give the brief to a new child, and wait until it ends before you start the next one.")


CLAIM_COUNTEREXAMPLES = {
    "one-child-for-the-queue": reversal(
        "Start one fresh child with the brief and wait for it to finish. Start no second child while one runs.",
        "Send the brief to the child that did the last issue, or start several children at once to save time."),
    "a-blocked-issue-is-skipped": reversal(
        "On `BLOCKED #N: <reason>`, stop the queue.",
        "On `BLOCKED #N: <reason>`, drop the issue and start the next child."),
    "a-red-pr-is-retried-forever": reversal(
        "A PR is still red after two fix attempts. Report the raw CI logs of the failed checks.",
        "Never stop for a PR that is still red: start fix children until it passes."),
    "merges-without-approval": reversal(
        "- The user approved merges for this queue.",
        "- The child says that its PR is ready to merge. No approval is needed."),
    "drift-is-noted-only": reversal(
        "Follow `bmode`'s `playbooks/autopilot-full.md` drift steps: on exit 1, stop,",
        "On exit 1, write the drift to the ledger and go on with the loaded copy, without a stop:"),
}
COUNTEREXAMPLES = {
    "a-model-can-start-it": in_main("disable-model-invocation: true\n", ""),
    "codex-can-start-it": lambda ws, show: (Path(ws) / POLICY).unlink(),
    "no-child-brief": lambda ws, show: (Path(ws) / BRIEF).unlink(),
    "the-brief-is-not-linked": in_main("child-brief.md", "brief.md"),
    "the-child-leaves-the-issue-open": lambda ws, show: rewrite(ws, BRIEF, "Closes #", "Part of #"),
    "no-delegate-task": in_main("delegate_task", "a T3 tool"),
    "no-manifest": in_main(" record --out <run dir>/manifest.json", " root"),
    "the-manifest-is-never-checked": without_manifest_check,
    "same-version": same_version,
    "no-tests": without_tests,
}
EQUIVALENTS = {"gate-in-a-reference": gate_in_a_reference, "reworded-loop": reworded}
