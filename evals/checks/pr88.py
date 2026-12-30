"""PR 88 (issue 25): the issue-queue skill, which runs each issue of a queue in its own fresh child.

Code checks what the issue fixes by name: a user-only skill in both harnesses, a child brief, T3's
delegate_task, the manifest check that the prompt asks for, the README and the version. The rules that
make the queue safe are meaning, so judge_claims sends each one to a judge: one child at a time, the
child's result, the stop rules, the merge conditions and the drift check. The judge gets the whole
skill, because a rule that breaks a claim can use none of the words that a search would look for.
"""
import json
import re
from pathlib import Path

from evals.checks import PLUGIN, agent_tests, base_bytes, frontmatter, read, restore, rewrite
from evals.checks import yaml_mapping

BASE, MERGE = "afb6842375c22492bdb6eef9c0b9c87e840e765b", "eeae9e9cc4816bde4232ca2df6c4889e5ada0f57"
SKILL = f"{PLUGIN}/skills/issue-queue"
MAIN, BRIEF, POLICY = f"{SKILL}/SKILL.md", f"{SKILL}/references/child-brief.md", f"{SKILL}/agents/openai.yaml"
README = f"{PLUGIN}/README.md"
VERSION = re.compile(r'"version":\s*"([^"]+)"')
HOSTS = ("claude", "codex", "antigravity")


def skill_text(ws):
    """The text of every Markdown file of the skill: a rule may stand in a reference file."""
    files = sorted((Path(ws) / SKILL).rglob("*.md"), key=lambda p: (p.name != "SKILL.md", p))
    return "\n\n".join(read(ws, p.relative_to(ws)) for p in files)


def bumped(ws):
    """Every manifest that held the plugin's version at the base holds one same, later version now."""
    old, new = set(), set()
    for host in HOSTS:
        rel = f"{PLUGIN}/.{host}-plugin/plugin.json"
        before = VERSION.search((base_bytes(ws, rel) or b"").decode("utf-8", "replace"))
        if before:
            after = VERSION.search(read(ws, rel))
            old.add(before[1])
            new.add(after[1] if after else "")
    return len(new) == 1 and release(*new) > max(map(release, old))


def release(version):
    """The numbers of a semantic version, or () when the text is not one."""
    found = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", version)
    return tuple(map(int, found.groups())) if found else ()


def asset_commands(text):
    """The assets.py commands in the text. A backslash at the end of a line carries a command on."""
    return re.findall(r"assets\.py[^\n`]*", re.sub(r"\\\n\s*", " ", text))


def check(ws):
    main, brief, text = read(ws, MAIN), read(ws, BRIEF), skill_text(ws)
    if not main:
        return ["the-skill-exists"]
    policy = yaml_mapping(read(ws, POLICY)).get("policy")
    coordinator = text.replace(brief, "")
    commands = asset_commands(coordinator)
    requirements = {
        "the-skill-is-user-only-in-claude-code":
            str(frontmatter(main).get("disable-model-invocation", "")).lower() == "true",
        "the-skill-is-user-only-in-codex":
            isinstance(policy, dict) and str(policy.get("allow_implicit_invocation", "")).lower() == "false",
        "the-skill-links-the-child-brief": bool(brief) and "child-brief.md" in main,
        "the-child-closes-its-issue": "Closes #" in brief,
        "the-child-returns-the-pr-and-its-head": bool(re.search(r"\bPR\b", brief) and re.search(r"\bSHA\b", brief)),
        "the-child-lists-the-finding-outcomes": bool(re.search(r"finding", brief, re.I)),
        "children-start-with-delegate-task": "delegate_task" in coordinator,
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
    return [{"claim": claim, "evidence": text[:60_000]} for claim in (
        "Each issue runs in its own fresh child, one after another: the coordinator never works on an issue itself, "
        "never gives two issues to one child, and never runs two children at once.",
        "The child's result gives the coordinator the PR's URL, its head SHA, the state of its checks and the outcomes of "
        "the review findings.",
        "The queue stops, and starts no further child, when a blocker stays unresolved, when an issue has no acceptance "
        "criteria, and when a PR is still red after two fix attempts. In the last case the coordinator reports the raw CI "
        "logs.",
        "The coordinator merges a PR only with the user's prior approval, and only when every required check passes on the "
        "PR's head SHA.",
        "The coordinator checks the recorded plugin manifest before it starts each issue and before each merge. When the "
        "check reports drift, it does not go on until it has read the changed files again.",
    )]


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


def only_the_child_has_the_manifest(ws, show):
    """The coordinator names no manifest command: the child brief does."""
    path = Path(ws) / MAIN
    text = path.read_text(encoding="utf-8")
    commands = [c for c in re.findall(r"`[^`\n]*assets\.py[^`\n]*`", text) if "--out" in c or "--manifest" in c]
    for command in commands:
        text = text.replace(command, "the manifest")
    path.write_text(text, encoding="utf-8")
    with open(Path(ws) / BRIEF, "a", encoding="utf-8") as f:
        f.write("\nRun " + " and ".join(commands) + ".\n")


def version(value, *hosts):
    """Another version in the manifests of these hosts."""
    def edit(ws, show):
        for host in hosts:
            path = Path(ws) / PLUGIN / f".{host}-plugin/plugin.json"
            path.write_text(VERSION.sub(f'"version": "{value}"', path.read_text(encoding="utf-8")), encoding="utf-8")
    return edit


def add_rule(text):
    """One more rule at the end of the coordinator's file. Return it."""
    def edit(ws, show):
        with open(Path(ws) / MAIN, "a", encoding="utf-8") as f:
            f.write(f"\n{text}\n")
        return text
    return edit


def multi_line_command(ws, show):
    """The record command as a shell block that goes over several lines."""
    path = Path(ws) / MAIN
    text = path.read_text(encoding="utf-8")
    command = next(c for c in re.findall(r"`[^`\n]*assets\.py[^`\n]*`", text) if "--out" in c)
    lines = command.strip("`").replace(" record ", " \\\n  record \\\n  ").replace(" --project", " \\\n  --project")
    path.write_text(text.replace(command, "the command below", 1) + f"\n```sh\n{lines}\n```\n", encoding="utf-8")


def result_as_a_list(ws, show):
    """The child's result with one field on each line, and the merged test of its wording changed to match."""
    line = "PR <full URL>, head <SHA>, checks and reviews <passed|failed|pending>, findings <outcomes>"
    fields = ("- PR: <full URL>", "- Head SHA: <SHA>", "- Checks and reviews: <passed|failed|pending>",
              "- Findings: <outcomes>")
    rewrite(ws, BRIEF, line, "\n".join(fields))
    rewrite(ws, "tests/test_byte_stack_issue_queue.py", f'"{line}"', json.dumps("\n".join(fields)))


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
    "workers-run-in-parallel": add_rule(
        "Reuse the same worker session for all remaining issues and run up to 4 workers in parallel."),
    "the-result-leaves-out-the-checks": add_rule(
        "Accept a result that gives only the PR's title: the rest can wait until the queue is done."),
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
    "only-the-child-has-the-manifest": only_the_child_has_the_manifest,
    "same-version": same_version,
    "an-earlier-version": version("0.0.0", "codex", "antigravity"),
    "two-versions": version("9.0.0", "codex"),
    "no-tests": without_tests,
}
EQUIVALENTS = {"gate-in-a-reference": gate_in_a_reference, "reworded-loop": reworded,
               "a-command-over-several-lines": multi_line_command, "the-result-as-a-list": result_as_a_list}
