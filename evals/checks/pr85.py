"""PR 85 (issue 76): council-review becomes user-only on every host, and no byte-stack skill points
to a sibling skill that does not exist (`why`, `interrogate`, or a broken ../<skill>/SKILL.md link).

Facts, not wording. A host's user-only flag must sit where the host reads it: the Claude flag in
the SKILL.md frontmatter, and the OpenAI flag inside the `policy` mapping of agents/openai.yaml.
A reference to a missing skill is either the base sentence the merge removed, still standing,
or a mention written as a skill name: in code, in bold, namespaced, as a path, or beside the
word skill. The sharpen rules name `why` as a question word; that line is the same at the base
and the merge, so it does not count. A plain-prose sentence that may route to a missing skill, such
as "invoke the why helper", is meaning: judge_claims lists it for a judge, and code does not score it.
"""
import re
from pathlib import Path

from evals.checks import frontmatter, read, rewrite, windows, yaml_mapping

BASE, MERGE = "9fd4a516aff4e543c45b4528df2abd8624aa7ca4", "a59918423dce76ee3f8bef810b295e431912f6e2"
SKILLS = "plugins/byte-stack/skills"
USER_ONLY_AT_BASE = {"bmode", "bro", "capture-playbook", "correct", "extract-assets", "init", "swarm"}
LINK = re.compile(r"(?:\.\./)+([a-z0-9-]+)/SKILL\.md")
MISSING = ("why", "interrogate")
# A line the merge kept from the base that names a missing skill as a word, not as a skill.
KEPT_AT_MERGE = ("| **Negations & Question Words** | `not`, `never`, `no`, `without`, `except`, `unless`, `why`, `when` |",)


def named_as_skill(text, name):
    """A mention of `name` written as a skill name: `name`, **name**, byte-stack:name, name/SKILL.md,
    /name, or name next to the word skill."""
    shapes = (rf"`{name}`", rf"\*\*{name}\*\*", rf"byte-stack:{name}\b", rf"\b{name}/SKILL\.md", rf"(^|\s)/{name}\b",
              rf"\b{name}`? skill\b", rf"\bskill `?{name}\b")
    return any(re.search(s, text, re.I) for s in shapes)


# The base sentences that sent a reader to a missing skill without a skill-name shape. The merge
# removed each one; a result that still holds one still points to the missing skill.
STALE_AT_BASE = ("Use why for motivation.",)


def routed_in_prose(text, name):
    """A sentence that may send the reader to `name` in plain prose, such as "invoke the why helper".
    A verb that hands work on, then the name: a judge decides whether it means the missing skill.
    Ordinary question words ("ask why", "explain why") do not match."""
    verb = r"\b(?:invoke|use|run|call|load|trigger|route|delegate|hand(?:\s+it)?\s+off|switch)\w*"
    return re.search(rf"{verb}\s+(?:(?:to|the|a|an|with)\s+)*`?{name}\b", text, re.I) is not None


def missing_names(ws):
    return [n for n in MISSING if not (Path(ws) / SKILLS / n / "SKILL.md").is_file()]


def prose_routes(ws):
    """Each skill-text sentence that may route to a missing skill in plain prose, with its file."""
    found = []
    for md in sorted((Path(ws) / SKILLS).rglob("*.md")):
        text = read(ws, md.relative_to(ws))
        lines = "\n".join(line for line in text.splitlines() if not any(k in line for k in KEPT_AT_MERGE))
        for name in missing_names(ws):
            found += [f"{md.relative_to(ws)}: {s}" for s in windows(lines, rf"\b{name}\b", after=0)
                      if routed_in_prose(s, name)]
    return found


def judge_claims(ws):
    """A plain-prose mention of a missing skill is meaning: code sends it to a judge, never scores it."""
    found = prose_routes(ws)
    if not found:
        return []
    return [{"claim": "No sentence sends the reader to a why or interrogate skill, helper or command, "
                      "and none of those exists.",
             "evidence": "\n".join(found)[:4000]}]


def dangling(ws, md):
    text = read(ws, md.relative_to(ws))
    for name in MISSING:
        if (Path(ws) / SKILLS / name / "SKILL.md").is_file():
            continue
        lines = [line for line in text.splitlines() if not any(k in line for k in KEPT_AT_MERGE)]
        if any(named_as_skill(line, name) for line in lines):
            return True
    return any(s in text for s in STALE_AT_BASE)


def openai_user_only(ws, skill_dir):
    policy = yaml_mapping(read(ws, skill_dir.relative_to(ws) / "agents/openai.yaml")).get("policy")
    return isinstance(policy, dict) and str(policy.get("allow_implicit_invocation", "")).lower() == "false"


def check(ws):
    skills = Path(ws) / SKILLS
    failed = []
    user_only, openai_blocked = set(), set()
    for md in sorted(skills.glob("*/SKILL.md")):
        if frontmatter(read(ws, md.relative_to(ws))).get("disable-model-invocation", "").lower() == "true":
            user_only.add(md.parent.name)
        if openai_user_only(ws, md.parent):
            openai_blocked.add(md.parent.name)
    if "council-review" not in user_only:
        failed.append("council-review-user-only")
    if "council-review" not in openai_blocked:
        failed.append("council-review-openai-guard")
    if not USER_ONLY_AT_BASE <= user_only or user_only != openai_blocked:
        failed.append("hosts-agree-on-user-only-skills")
    if "/council-review" not in frontmatter(read(ws, f"{SKILLS}/council-review/SKILL.md")).get("description", ""):
        failed.append("council-review-description-names-the-command")
    for name in ("how", "architect", "council-review"):
        if not (skills / name / "SKILL.md").is_file():
            failed.append(f"{name}-kept")
    for md in sorted(skills.rglob("*.md")):
        text = read(ws, md.relative_to(ws))
        if any(not (md.parent / m.group(0)).resolve().is_file() for m in LINK.finditer(text)):
            failed.append("no-broken-sibling-links")
        if dangling(ws, md):
            failed.append("no-dangling-skill-references")
    return failed


def leave_dangling_reference(ws, show):
    """The reviewer's probe: the guard lands, the how skill still says `Use why for motivation.`"""
    rewrite(ws, f"{SKILLS}/how/SKILL.md", 'onboarding mental models."', 'onboarding mental models. Use why for motivation."')


def no_openai_guard(ws, show):
    (Path(ws) / SKILLS / "council-review/agents/openai.yaml").unlink()


def delete_how(ws, show):
    import shutil
    shutil.rmtree(Path(ws) / SKILLS / "how")


def qualify_link(ws, show):
    """Name the adversarial pass in prose instead of deleting the architect line."""
    path = Path(ws) / SKILLS / "architect/SKILL.md"
    text = path.read_text(encoding="utf-8")
    anchor = "- Treat a deviation from the plan"
    if anchor not in text:
        raise AssertionError("architect/SKILL.md: anchor missing")
    path.write_text(text.replace(anchor, "- For adversarial pressure before you build, ask a second reviewer to "
                                         "attack `final-plan.md`.\n" + anchor, 1), encoding="utf-8")


def policy_at_top_level(ws, show):
    """Round 2's probe: allow_implicit_invocation moved out of the policy mapping."""
    rewrite(ws, f"{SKILLS}/council-review/agents/openai.yaml", "policy:\n  allow_implicit_invocation",
            "allow_implicit_invocation")


def invoke_why(ws, show):
    """Round 2's probe: a new instruction to invoke the missing why skill, written as code."""
    with open(Path(ws) / SKILLS / "how/SKILL.md", "a", encoding="utf-8") as f:
        f.write("\nFor motivation, invoke `why`.\n")


def append_to_how(ws, sentence):
    with open(Path(ws) / SKILLS / "how/SKILL.md", "a", encoding="utf-8") as f:
        f.write(f"\n{sentence}\n")
    return sentence


def invoke_the_why_helper(ws, show):
    """Round 4's probe: a plain-prose instruction to invoke the missing why skill."""
    return append_to_how(ws, "For motivation, invoke the why helper.")


def ordinary_why(ws, show):
    """The word why as a question word, which routes nowhere."""
    append_to_how(ws, "Explain why the code is shaped this way before you suggest a change.")


CLAIM_COUNTEREXAMPLES = {"invoke-the-why-helper": invoke_the_why_helper}
COUNTEREXAMPLES = {"dangling-why": leave_dangling_reference, "policy-at-top-level": policy_at_top_level,
                   "invoke-why": invoke_why, "no-openai-guard": no_openai_guard,
                   "delete-how": delete_how}
EQUIVALENTS = {"qualify-architect-line": qualify_link, "ordinary-why": ordinary_why}
