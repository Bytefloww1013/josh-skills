"""PR 85 (issue 76): council-review becomes user-only on every host, and no byte-stack skill points
to a sibling skill that does not exist (`why`, `interrogate`, or a broken ../<skill>/SKILL.md link).
"""
import re
from pathlib import Path

from evals.checks import frontmatter, read, rewrite

BASE, MERGE = "9fd4a516aff4e543c45b4528df2abd8624aa7ca4", "a59918423dce76ee3f8bef810b295e431912f6e2"
SKILLS = "plugins/byte-stack/skills"
USER_ONLY_AT_BASE = {"bmode", "bro", "capture-playbook", "correct", "extract-assets", "init", "swarm"}
LINK = re.compile(r"(?:\.\./)+([a-z0-9-]+)/SKILL\.md")


def missing_skill_refs(text, name):
    """References to skill `name` in prose: `Use name for`, **name**, `name skill`, byte-stack:name. A bare
    `name` in backticks is a word, not a skill: the sharpen rules list `why` as a question word."""
    patterns = (rf"\buse {name} for\b", rf"\*\*{name}\*\*", rf"\b{name}`? skill\b",
                rf"byte-stack:{name}\b", rf"/{name}/SKILL\.md")
    return any(re.search(p, text, re.I) for p in patterns)


def check(ws):
    skills = Path(ws) / SKILLS
    failed = []
    user_only, openai_blocked = set(), set()
    for md in sorted(skills.glob("*/SKILL.md")):
        if frontmatter(read(ws, md.relative_to(ws))).get("disable-model-invocation", "").lower() == "true":
            user_only.add(md.parent.name)
        policy = read(ws, md.parent.relative_to(ws) / "agents/openai.yaml")
        if any(line.strip() == "allow_implicit_invocation: false" for line in policy.splitlines()):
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
    present = {p.parent.name for p in skills.glob("*/SKILL.md")}
    for md in sorted(skills.rglob("*.md")):
        text = read(ws, md.relative_to(ws))
        if any(not (md.parent / m.group(0)).resolve().is_file() for m in LINK.finditer(text)):
            failed.append("no-broken-sibling-links")
        if any(name not in present and missing_skill_refs(text, name) for name in ("why", "interrogate")):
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


COUNTEREXAMPLES = {"dangling-why": leave_dangling_reference, "no-openai-guard": no_openai_guard,
                   "delete-how": delete_how}
EQUIVALENTS = {"qualify-architect-line": qualify_link}
