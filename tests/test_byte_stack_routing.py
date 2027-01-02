"""Deterministic Tier-1 structural and Tier-2 offline TF-IDF routing validation tests.

Run from any directory with:
    python3 tests/test_byte_stack_routing.py
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
import warnings

ROOT = Path(__file__).resolve().parents[1]
CUSTOM_SKILLS = ROOT / "skills/Custom"
STANDALONE_ROOTS = tuple(sorted(path for path in (ROOT / "skills").iterdir() if path.is_dir()))
BYTE_STACK_SKILLS = ROOT / "plugins/byte-stack/skills"
ARCH_SKILLS = ROOT / "plugins/arch-skills/skills"
BMODE_SKILL = BYTE_STACK_SKILLS / "bmode/SKILL.md"
PRINCIPLE_CARDS = BYTE_STACK_SKILLS / "bmode/references/principles"
CONTEXT_GUARD_CARD = PRINCIPLE_CARDS / "principle-guard-the-context-window.md"
LAUNCH = BYTE_STACK_SKILLS / "bmode/bin/launch.sh"
PLUGIN_SKILL_ROOTS = (
    ("byte-stack", BYTE_STACK_SKILLS),
    ("arch-skills", ARCH_SKILLS),
)

FRONTMATTER_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
USER_ONLY_BODY_RE = re.compile(r"Only the user starts|Never start it yourself", re.IGNORECASE)
SIBLING_SKILL_LINK_RE = re.compile(r"(?:\.\./)+([A-Za-z0-9_.-]+)/SKILL\.md")
PRINCIPLE_SLUG_RE = re.compile(r"(?<![\w-])principle-[a-z0-9]+(?:-[a-z0-9]+)*(?![\w-])")
ARCH_SKILL_REF_RE = re.compile(r"`arch-skills:([a-z0-9][a-z0-9_-]*)`")
BYTE_STACK_SKILL_REF_RE = re.compile(r"`byte-stack:([a-z0-9][a-z0-9_-]*)`")
BACKTICKED_KEBAB_REF_RE = re.compile(r"`/?([a-z0-9]+(?:-[a-z0-9]+)+)`")
BACKTICKED_ONEWORD_REF_RE = re.compile(
    r"(?:\b(?:[Uu]se|[Rr]un|[Ii]nvoke|[Ww]ith)\s+`/?|`/)([a-z0-9]+)`"
)
BMODE_REF_EXEMPT_KEBAB = frozenset({"arch-skills", "byte-agent"})
TOKEN_RE = re.compile(r"[a-z0-9]+")
CONTEXT_GUARD_SIGNALS = re.compile(
    r"\b(context window|keep.*context.*lean|read many files|bulk read)\b",
    re.IGNORECASE,
)
NOT_FOR_BOUNDARY = re.compile(r"\bnot for\b", re.IGNORECASE)

# The most characters for the model-invocable descriptions of all roots together. The audit holds the other limits.
ALL_ROOTS_MODEL_BUDGET = 4500

EXPECTED_BYTE_STACK_USER_ONLY = frozenset({
    "architect",
    "audit",
    "bmode",
    "byte-swarm",
    "capture-playbook",
    "catch-up",
    "correct",
    "council-review",
    "extract-assets",
    "figure-it-out",
    "init",
    "issue-queue",
})

# Explicit allowlist of byte-stack skills intentionally not referenced by bmode/SKILL.md,
# bmode/playbooks/*.md, or bmode/references/. Every entry must explain why bmode does not route to it.
BMODE_UNREFERENCED_ALLOWLIST: dict[str, str] = {
    "audit": "Standalone user-only plugin audit (/audit) invoked directly by the user.",
    "catch-up": "Only the user starts /catch-up to resume or drop an old thread.",
    "init": "Standalone user-only repository initializer (/init) invoked directly by the user.",
}

COLLISION_ERROR_THRESHOLD = 0.75
COLLISION_WARN_THRESHOLD = 0.50

STOPWORDS = frozenset({
    "a", "an", "and", "any", "apply", "are", "as", "at", "be", "before",
    "between", "both", "by", "can", "do", "does", "each", "for", "from",
    "has", "have", "how", "if", "in", "into", "is", "it", "its", "may",
    "more", "no", "not", "of", "on", "one", "only", "or", "other", "over",
    "same", "should", "so", "such", "than", "that", "the", "their", "them",
    "then", "there", "these", "they", "this", "through", "to", "two", "up",
    "use", "using", "when", "where", "which", "while", "who", "with",
    "without", "you", "your",
})

STEM_RULES = (
    ("ational", "ate", 2),
    ("tional", "tion", 2),
    ("encies", "enc", 2),
    ("ancies", "anc", 2),
    ("ency", "enc", 2),
    ("ancy", "anc", 2),
    ("ent", "enc", 4),
    ("izations", "ize", 2),
    ("ization", "ize", 2),
    ("ations", "ate", 2),
    ("ation", "ate", 2),
    ("ities", "ity", 2),
    ("ments", "", 3),
    ("ment", "", 3),
    ("ings", "", 3),
    ("ing", "", 3),
    ("ied", "y", 2),
    ("ies", "y", 2),
    ("ers", "", 3),
    ("er", "", 3),
    ("ed", "", 3),
    ("ly", "", 3),
    ("es", "", 3),
    ("s", "", 3),
)


@dataclass(frozen=True)
class Collision:
    similarity: float
    left: str
    right: str


@dataclass(frozen=True)
class PositiveFixture:
    query: str
    expected_owner: str
    max_rank: int


@dataclass(frozen=True)
class NegativeNearMissFixture:
    query: str
    forbidden_owner: str
    expected_owner: str


# Paraphrased positive prompts (not copied from skill descriptions).
GOLDEN_POSITIVE_FIXTURES = (
    PositiveFixture(
        query="take over a teammate's PR and finish their branch",
        expected_owner="skill:takeover",
        max_rank=1,
    ),
    PositiveFixture(
        query="open a pull request for my branch",
        expected_owner="skill:file-pr",
        max_rank=1,
    ),
    PositiveFixture(
        query="leave comments on this GitHub PR",
        expected_owner="skill:leaving-pr-comments",
        max_rank=1,
    ),
    PositiveFixture(
        query="prepare this tested change for review",
        expected_owner="playbook:opening-a-pr.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="review this existing pull request for bugs and risk",
        expected_owner="playbook:code-review.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="land an approved stack of dependent PRs",
        expected_owner="playbook:shipping.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="diagnose why a systemd service keeps failing from its journalctl log",
        expected_owner="playbook:runtime-forensics.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="monitor the PR until required checks finish",
        expected_owner="playbook:shipping.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="pause this coding session cleanly when a handoff notice fires",
        expected_owner="skill:byte-handoff",
        max_rank=1,
    ),
    PositiveFixture(
        query="resume leftover work from a previous coding session handoff",
        expected_owner="playbook:session-pickup.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="check what downstream callers this patch could break beyond the diff before merging",
        expected_owner="skill:blast-radius",
        max_rank=1,
    ),
    PositiveFixture(
        query="alter a persisted database schema and migrate existing records safely",
        expected_owner="playbook:new-migration.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="investigate a measured latency regression in benchmarks",
        expected_owner="playbook:perf-issue.md",
        max_rank=3,
    ),
    PositiveFixture(
        query="strip robotic ai phrasing and filler from cli error messages and help text",
        expected_owner="skill:unslop",
        max_rank=1,
    ),
    PositiveFixture(
        query="walk through subsystem runtime flow and explain which package owns this layer",
        expected_owner="skill:how",
        max_rank=1,
    ),
    PositiveFixture(
        query="file a github issue with structured requirements and labels via gh cli",
        expected_owner="skill:gen-issue",
        max_rank=1,
    ),
    PositiveFixture(
        query="build two competing architectural plans and pick the better one before coding",
        expected_owner="skill:architect",
        max_rank=1,
    ),
    PositiveFixture(
        query="explain a specific repository behavior with cited file paths and symbols without editing code",
        expected_owner="playbook:investigation.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="author a new agent skill with an invocation contract and bundled resources",
        expected_owner="playbook:authoring-a-skill.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="compare candidate prompt revisions against a baseline to measure pass rate changes",
        expected_owner="playbook:eval.md",
        max_rank=1,
    ),
    PositiveFixture(
        query="trim token noise and rewrite a verbose agent instruction using glossary terms",
        expected_owner="skill:sharpen",
        max_rank=1,
    ),
    PositiveFixture(
        query="make a draft PR from these commits",
        expected_owner="skill:file-pr",
        max_rank=1,
    ),
    PositiveFixture(
        query="create a ticket on GitHub for this bug",
        expected_owner="skill:gen-issue",
        max_rank=1,
    ),
    PositiveFixture(
        query="review my changes before I push them",
        expected_owner="skill:review-loop",
        max_rank=1,
    ),
    PositiveFixture(
        query="write a new how-to guide for the docs folder",
        expected_owner="skill:docs-add",
        max_rank=1,
    ),
    PositiveFixture(
        query="check whether the documentation still matches the code",
        expected_owner="skill:docs-review",
        max_rank=1,
    ),
)

# Negative near-miss prompts: the forbidden skill must compete (score > 0),
# must NOT win rank 1, and the expected owner must outrank the forbidden skill.
GOLDEN_NEGATIVE_FIXTURES = (
    NegativeNearMissFixture(
        query="stop work and write a pause handoff before context runs out or a break",
        forbidden_owner="playbook:session-pickup.md",
        expected_owner="skill:byte-handoff",
    ),
    NegativeNearMissFixture(
        query="pick up unfinished work after a break using the latest handoff notes",
        forbidden_owner="skill:byte-handoff",
        expected_owner="playbook:session-pickup.md",
    ),
    NegativeNearMissFixture(
        query="build two competing architectural plans for a large non-trivial design choice before coding",
        forbidden_owner="skill:figure-it-out",
        expected_owner="skill:architect",
    ),
    NegativeNearMissFixture(
        query="strip robotic filler and ai tells from technical writing and error messages",
        forbidden_owner="skill:technical-writing",
        expected_owner="skill:unslop",
    ),
    NegativeNearMissFixture(
        query="walk through subsystem architecture and ownership before changing code or documentation",
        forbidden_owner="skill:docs-review",
        expected_owner="skill:how",
    ),
    NegativeNearMissFixture(
        query="walk through subsystem architecture, runtime flow, and package ownership for a repository feature",
        forbidden_owner="playbook:investigation.md",
        expected_owner="skill:how",
    ),
    NegativeNearMissFixture(
        query="answer how a specific repository behavior works with cited file paths and symbols",
        forbidden_owner="skill:how",
        expected_owner="playbook:investigation.md",
    ),
    NegativeNearMissFixture(
        query="build a new agent skill package with its invocation contract, trigger, and bundled files",
        forbidden_owner="skill:sharpen",
        expected_owner="playbook:authoring-a-skill.md",
    ),
    NegativeNearMissFixture(
        query="create a new agent skill with its contract and bundled resources for skill changes",
        forbidden_owner="playbook:eval.md",
        expected_owner="playbook:authoring-a-skill.md",
    ),
    NegativeNearMissFixture(
        query="measure the effect of a skill change by comparing candidate outputs against a baseline",
        forbidden_owner="playbook:authoring-a-skill.md",
        expected_owner="playbook:eval.md",
    ),
    NegativeNearMissFixture(
        query="measure how a rewritten prompt performs against a baseline on representative tasks",
        forbidden_owner="skill:sharpen",
        expected_owner="playbook:eval.md",
    ),
    NegativeNearMissFixture(
        query="clean up, compress, and optimize wording in an existing agent skill file with glossary terms",
        forbidden_owner="playbook:authoring-a-skill.md",
        expected_owner="skill:sharpen",
    ),
    NegativeNearMissFixture(
        query="compress and optimize a verbose prompt with token hygiene and a depth audit",
        forbidden_owner="playbook:eval.md",
        expected_owner="skill:sharpen",
    ),
)


def run_assets(launch: Path, *args: str) -> subprocess.CompletedProcess:
    """Run `byte-stack assets` of the plugin that holds this launcher."""
    return subprocess.run(
        ["/bin/sh", str(launch), "byte-stack", "assets", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )


def host_program(programs: Path = LAUNCH.parent) -> Path:
    """Return the committed byte-stack program for this computer, from the folder that `launch.sh` picks."""
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(platform.machine(), platform.machine())
    program = programs / f"{platform.system().lower()}-{machine}/byte-stack"
    if not program.is_file():
        raise FileNotFoundError(f"no byte-stack program for this computer: {program}")
    return program


def run_audit(launch: Path) -> dict:
    """Run the shipped `byte-stack audit` on the plugin that holds this launcher, and return its static checks."""
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run(
            ["/bin/sh", str(launch), "byte-stack", "audit", "plan", "--full", "--out", f"{tmp}/run"],
            cwd=tmp, env={**os.environ, "BYTE_STACK_BIN": str(host_program())}, capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"byte-stack audit failed: {proc.stderr}")
        return json.loads(Path(tmp, "run/static.json").read_text(encoding="utf-8"))


def audit_skills(skills_dir: Path) -> dict:
    """Run the shipped `byte-stack audit` on a folder of skills, and return its static checks.

    The audit holds the only copy of the rules for invocation, `agents/openai.yaml`, description length and host
    commands. It reads just the plugin around it, so the skills of each root go into a temporary byte-stack plugin.
    """
    with tempfile.TemporaryDirectory() as tmp:
        plugin = Path(tmp) / "plugin"
        for source in (*skills_dir.glob("*/SKILL.md"), *skills_dir.glob("*/agents/openai.yaml")):
            target = plugin / "skills" / source.relative_to(skills_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        skills = len(list(plugin.glob("skills/*/SKILL.md")))
        (plugin / ".claude-plugin").mkdir(parents=True)
        (plugin / ".claude-plugin/plugin.json").write_text('{"name": "byte-stack"}\n', encoding="utf-8")
        for needed in ("bmode/bin/launch.sh", "audit/references/reviewer.md", "audit/references/refuter.md"):
            (plugin / "skills" / needed).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(BYTE_STACK_SKILLS / needed, plugin / "skills" / needed)
        if not (plugin / "skills/bmode/SKILL.md").exists():
            # The program looks for bmode to find its plugin. An empty description adds nothing to the budgets.
            (plugin / "skills/bmode/SKILL.md").write_text("---\nname: bmode\n---\n", encoding="utf-8")
            skills += 1
        static = run_audit(plugin / "skills/bmode/bin/launch.sh")
    if static["total_skills"] != skills:
        raise RuntimeError("byte-stack audit read another plugin")
    return static


def find_audit_errors(skills_dir: Path) -> list[str]:
    """List what the shipped audit reports about invocation and size, one line for each finding."""
    has_bmode = (skills_dir / "bmode").is_dir()
    return [
        f"{found['path'].removeprefix('skills/')}: {found['problem']}"
        for found in audit_skills(skills_dir)["findings"]
        if found["kind"] in ("invocation", "size") and (has_bmode or not found["path"].startswith("skills/bmode/"))
    ]


def playbook_size_problems(launch: Path) -> list[str]:
    """Return each finding of the audit about the size of a playbook, also one about bytes that it can't count."""
    return [
        f"{Path(found['path']).name}: {found['problem']}"
        for found in run_audit(launch)["findings"]
        if found["kind"] == "size" and found["path"].startswith("skills/bmode/playbooks/")
    ]


def oversized_playbooks(launch: Path) -> dict[str, int]:
    """Return each playbook that is over the byte limit of the audit, with the bytes that the audit counts for it."""
    problem = re.compile(r"The playbook and what it requires are (\d+) bytes")
    return {
        Path(found["path"]).name: int(match[1])
        for found in run_audit(launch)["findings"]
        if (match := problem.match(found["problem"]))
    }


def _parse_yaml_scalar(raw_val: str, path: str) -> object:
    val = raw_val.strip()
    if val.startswith('"'):
        if len(val) < 2 or not val.endswith('"'):
            raise ValueError(f"unterminated double-quoted YAML value in {path}")
        try:
            decoded = json.loads(val)
        except ValueError as exc:
            raise ValueError(f"invalid double-quoted YAML string in {path}") from exc
        if not isinstance(decoded, str):
            raise ValueError(f"expected YAML string in {path}")
        return decoded
    if val.startswith("'"):
        if len(val) < 2 or not val.endswith("'"):
            raise ValueError(f"unterminated single-quoted YAML value in {path}")
        inner = val[1:-1]
        if "'" in inner.replace("''", ""):
            raise ValueError(f"invalid single-quoted YAML string in {path}")
        return inner.replace("''", "'")
    if val.startswith("["):
        try:
            decoded = json.loads(val)
        except ValueError as exc:
            raise ValueError(f"invalid inline YAML list in {path}") from exc
        if not isinstance(decoded, list):
            raise ValueError(f"expected inline YAML list in {path}")
        return decoded
    if val.startswith(("{", "|", ">")):
        raise ValueError(f"unsupported YAML block/mapping construct in {path}")
    if val == "true":
        return True
    if val == "false":
        return False
    if ": " in val or " #" in val or val.endswith(":"):
        raise ValueError(f"unquoted YAML scalar containing ': ', ' #', or trailing ':' in {path}")
    return val


def parse_skill_frontmatter(
    content: str, path: str = "<skill>", *, allow_nested: bool = False
) -> tuple[dict[str, object], str]:
    """Parse YAML frontmatter from a SKILL.md document using stdlib only.

    With `allow_nested`, a one-level block of `key: value` lines (such as `metadata:` in a vendored skill) becomes a dict.
    """
    lines = content.splitlines()
    if not lines or lines[0] != "---":
        raise ValueError(f"missing opening frontmatter delimiter '---' in {path}")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError(f"unterminated frontmatter block in {path}")

    meta: dict[str, object] = {}
    active_list_key: str | None = None
    for line in lines[1:end_idx]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("\t"):
            raise ValueError(f"tab indentation in YAML frontmatter in {path}")
        if line.startswith(" "):
            stripped = line.lstrip(" ")
            if allow_nested and active_list_key is not None and re.match(r"[A-Za-z0-9_/-]+:\s", stripped):
                nested = meta[active_list_key] or {}
                if not isinstance(nested, dict):
                    raise ValueError(f"mixed YAML list and mapping in {path}")
                nested_key, nested_val = stripped.split(":", 1)
                nested[nested_key] = _parse_yaml_scalar(nested_val, path)
                meta[active_list_key] = nested
                continue
            if active_list_key is None or not stripped.startswith("- "):
                raise ValueError(f"unexpected indented YAML line in {path}")
            item_raw = stripped[2:].strip()
            if not item_raw:
                raise ValueError(f"empty YAML sequence item in {path}")
            target_list = meta[active_list_key]
            if not isinstance(target_list, list):
                raise ValueError(f"mixed YAML list and mapping in {path}")
            target_list.append(_parse_yaml_scalar(item_raw, path))
            continue

        active_list_key = None
        if line.startswith("-") or ":" not in line:
            raise ValueError(f"invalid YAML frontmatter line in {path}")
        raw_key, raw_val = line.split(":", 1)
        key = raw_key.strip()
        if not FRONTMATTER_KEY_RE.fullmatch(key):
            raise ValueError(f"invalid YAML frontmatter key '{key}' in {path}")
        if key in meta:
            raise ValueError(f"duplicate YAML frontmatter key '{key}' in {path}")
        if raw_val.strip() == "":
            meta[key] = []
            active_list_key = key
        else:
            meta[key] = _parse_yaml_scalar(raw_val, path)

    for key, value in meta.items():
        if isinstance(value, list) and not value:
            raise ValueError(f"empty YAML list for key '{key}' in {path}")

    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def validate_skill_tree(skills_dir: Path, *, allow_nested: bool = False) -> list[str]:
    """Run Tier-1 frontmatter, invocation-guard, body-guard, and sibling-link checks on a skills dir."""
    errors: list[str] = []
    if not skills_dir.is_dir():
        return [f"skills directory does not exist: {skills_dir}"]

    skill_dirs = sorted(
        entry for entry in skills_dir.iterdir()
        if entry.is_dir() and not entry.name.startswith(".") and entry.name != "__pycache__"
    )
    if not skill_dirs:
        return [f"no skill directories found under {skills_dir}"]

    for skill_dir in skill_dirs:
        skill_name = skill_dir.name
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            errors.append(f"{skill_name}: missing SKILL.md")
            continue
        try:
            meta, body = parse_skill_frontmatter(
                skill_md.read_text(encoding="utf-8"), str(skill_md), allow_nested=allow_nested
            )
        except ValueError as exc:
            errors.append(f"{skill_name}: {exc}")
            continue

        fm_name = meta.get("name")
        if not isinstance(fm_name, str) or fm_name != skill_name:
            errors.append(f"{skill_name}: frontmatter name {fm_name!r} does not match directory name")

        fm_desc = meta.get("description")
        if not isinstance(fm_desc, str) or not fm_desc.strip():
            errors.append(f"{skill_name}: frontmatter description must be a non-empty string")

        if USER_ONLY_BODY_RE.search(body) and meta.get("disable-model-invocation") is not True:
            errors.append(
                f"{skill_name}: SKILL.md body contains a user-only invocation guard phrase "
                "without disable-model-invocation: true"
            )

    errors.extend(find_audit_errors(skills_dir))
    errors.extend(find_broken_sibling_links(skills_dir))
    return errors


def find_broken_sibling_links(skills_dir: Path) -> list[str]:
    """Find broken or out-of-tree relative ../<skill>/SKILL.md links in Markdown files."""
    errors: list[str] = []
    root_resolved = skills_dir.resolve()
    for md_file in sorted(skills_dir.rglob("*.md")):
        text = md_file.read_text(encoding="utf-8")
        for match in SIBLING_SKILL_LINK_RE.finditer(text):
            rel_link = match.group(0)
            target = (md_file.parent / rel_link).resolve()
            try:
                target.relative_to(root_resolved)
                in_tree = True
            except ValueError:
                in_tree = False
            if not in_tree or not target.is_file():
                rel_md = md_file.relative_to(skills_dir)
                errors.append(f"{rel_md}: broken sibling link '{rel_link}'")
    return errors


def check_bmode_reachability(
    skills_dir: Path,
    allowlist: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Return (unexpected_orphans, stale_allowlist_entries) for byte-stack skills vs bmode."""
    bmode_dir = skills_dir / "bmode"
    corpus_parts: list[str] = []
    bmode_skill_md = bmode_dir / "SKILL.md"
    if bmode_skill_md.is_file():
        corpus_parts.append(bmode_skill_md.read_text(encoding="utf-8"))
    playbooks_dir = bmode_dir / "playbooks"
    if playbooks_dir.is_dir():
        for pb in sorted(playbooks_dir.glob("*.md")):
            corpus_parts.append(pb.read_text(encoding="utf-8"))
    refs_dir = bmode_dir / "references"
    if refs_dir.is_dir():
        for ref in sorted(refs_dir.rglob("*")):
            if "__pycache__" in ref.relative_to(refs_dir).parts or ref.suffix in {".pyc", ".pyo"}:
                continue
            if ref.is_file():
                corpus_parts.append(ref.read_text(encoding="utf-8"))
    bmode_corpus = "\n".join(corpus_parts)

    all_skills = sorted(p.parent.name for p in skills_dir.glob("*/SKILL.md"))
    referenced: set[str] = set()
    for name in all_skills:
        if name == "bmode":
            referenced.add(name)
            continue
        if "-" in name:
            pattern = rf"(?<![a-z0-9-]){re.escape(name)}(?![a-z0-9-])"
        else:
            pattern = rf"(?:byte-stack:|`|/|\b(?:[Uu]se|[Rr]un|[Ii]nvoke|with)\s+){re.escape(name)}(?![a-z0-9-])"
        if re.search(pattern, bmode_corpus):
            referenced.add(name)

    all_skill_set = set(all_skills)
    unexpected_orphans = sorted(
        name for name in all_skills
        if name not in referenced and name not in allowlist
    )
    stale_allowlist = sorted(
        name for name in allowlist
        if name not in all_skill_set or name in referenced
    )
    return unexpected_orphans, stale_allowlist


def find_unresolved_bmode_skill_refs(
    byte_stack_dir: Path,
    arch_skills_dir: Path,
) -> list[str]:
    """Find unresolved skill or playbook references in bmode/SKILL.md and bmode/playbooks/*.md."""
    bmode_dir = byte_stack_dir / "bmode"
    files: list[Path] = []
    bmode_skill_md = bmode_dir / "SKILL.md"
    if bmode_skill_md.is_file():
        files.append(bmode_skill_md)
    playbooks_dir = bmode_dir / "playbooks"
    if playbooks_dir.is_dir():
        files.extend(sorted(playbooks_dir.glob("*.md")))

    byte_stack_skills = {p.parent.name for p in byte_stack_dir.glob("*/SKILL.md")}
    principle_cards = {p.stem for p in (bmode_dir / "references/principles").glob("*.md")}
    arch_skills = {p.parent.name for p in arch_skills_dir.glob("*/SKILL.md")} if arch_skills_dir.is_dir() else set()
    bmode_playbooks = {p.stem for p in playbooks_dir.glob("*.md")} if playbooks_dir.is_dir() else set()
    known_bmode_targets = byte_stack_skills | bmode_playbooks

    errors: list[str] = []
    for md_file in files:
        rel = md_file.relative_to(bmode_dir)
        text = md_file.read_text(encoding="utf-8")

        for slug in dict.fromkeys(PRINCIPLE_SLUG_RE.findall(text)):
            if slug not in principle_cards:
                errors.append(f"{rel}: unresolved principle card '{slug}'")

        for name in dict.fromkeys(ARCH_SKILL_REF_RE.findall(text)):
            if name not in arch_skills:
                errors.append(f"{rel}: unresolved arch-skills reference 'arch-skills:{name}'")

        for name in dict.fromkeys(BYTE_STACK_SKILL_REF_RE.findall(text)):
            if name not in byte_stack_skills:
                errors.append(f"{rel}: unresolved byte-stack reference 'byte-stack:{name}'")

        for name in dict.fromkeys(BACKTICKED_KEBAB_REF_RE.findall(text)):
            if name in BMODE_REF_EXEMPT_KEBAB or name.startswith("principle-"):
                continue
            if name not in known_bmode_targets:
                errors.append(f"{rel}: unresolved skill or playbook reference '{name}'")

        for name in dict.fromkeys(BACKTICKED_ONEWORD_REF_RE.findall(text)):
            if name not in known_bmode_targets:
                errors.append(f"{rel}: unresolved one-word skill or playbook reference '{name}'")

    return errors


def stem_token(word: str) -> str:
    """Deterministic stdlib English suffix stemmer for offline TF-IDF routing."""
    if len(word) <= 3:
        return word
    stemmed = word
    for suffix, repl, min_stem in STEM_RULES:
        if stemmed.endswith(suffix) and len(stemmed) - len(suffix) >= min_stem:
            stemmed = stemmed[: -len(suffix)] + repl
            break
    if len(stemmed) >= 4 and stemmed[-1] == stemmed[-2] and stemmed[-1] not in "lsz":
        stemmed = stemmed[:-1]
    return stemmed


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in TOKEN_RE.findall(text.lower()):
        if len(raw) <= 1 or raw in STOPWORDS:
            continue
        stemmed = stem_token(raw)
        if stemmed and stemmed not in STOPWORDS:
            tokens.append(stemmed)
    return tokens


def load_byte_stack_routing_corpus(
    skills_dir: Path,
    custom_dir: Path | None = CUSTOM_SKILLS,
) -> tuple[dict[str, str], set[str]]:
    """Load byte-stack skill descriptions, bmode playbook triggers, and custom skills."""
    docs: dict[str, str] = {}
    user_only_ids: set[str] = set()
    for prefix, directory in (("skill", skills_dir), ("custom", custom_dir)):
        if directory is None or not directory.is_dir():
            continue
        for skill_md in sorted(directory.glob("*/SKILL.md")):
            meta, _ = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"), str(skill_md))
            desc = meta.get("description")
            if not isinstance(desc, str) or not desc.strip():
                raise ValueError(f"missing description in {skill_md}")
            doc_id = f"{prefix}:{skill_md.parent.name}"
            docs[doc_id] = desc.strip()
            if meta.get("disable-model-invocation") is True:
                user_only_ids.add(doc_id)

    listed = run_assets(skills_dir / "bmode/bin/launch.sh", "list-playbooks")
    if listed.returncode != 0:
        raise ValueError(listed.stderr)
    rows = [line.split("\t") for line in listed.stdout.splitlines()]
    triggers = {key: use_when.strip() for key, use_when, source in rows if source == "bundled"}
    for playbook in sorted((skills_dir / "bmode/playbooks").glob("*.md")):
        if not triggers.get(playbook.name):
            raise ValueError(f"missing trigger description in {playbook}")
        docs[f"playbook:{playbook.name}"] = triggers[playbook.name]
    return docs, user_only_ids


def find_unguarded_custom_duplicates(custom_dir: Path, byte_stack_dir: Path) -> list[str]:
    """Return descriptions of unguarded duplicates between custom_dir and byte_stack_dir."""
    if not custom_dir.exists():
        return []
    byte_stack_names: set[str] = set()
    for skill_md in sorted(byte_stack_dir.glob("*/SKILL.md")):
        meta, _ = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"), str(skill_md))
        byte_stack_names.add(skill_md.parent.name)
        if isinstance(meta.get("name"), str) and meta["name"]:
            byte_stack_names.add(meta["name"])

    findings: list[str] = []
    for skill_md in sorted(custom_dir.glob("*/SKILL.md")):
        meta, _ = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"), str(skill_md))
        name = str(meta.get("name", ""))
        desc = str(meta.get("description", ""))
        if name in byte_stack_names or skill_md.parent.name in byte_stack_names:
            findings.append(f"name overlap: {skill_md}")
        elif CONTEXT_GUARD_SIGNALS.search(desc):
            if NOT_FOR_BOUNDARY.search(desc):
                continue
            findings.append(f"context-guard overlap: {skill_md}")
    return findings


class TfidfRoutingIndex:
    """Offline, deterministic stemmed TF-IDF cosine scorer."""

    def __init__(self, documents: dict[str, str]) -> None:
        self.documents = dict(sorted(documents.items()))
        tokenized = {doc_id: tokenize(text) for doc_id, text in self.documents.items()}
        doc_count = len(tokenized)
        df: Counter[str] = Counter()
        for toks in tokenized.values():
            for term in set(toks):
                df[term] += 1
        self.idf = {term: math.log((doc_count + 1) / (count + 1)) + 1.0 for term, count in df.items()}
        self.oov_idf = math.log(doc_count + 1) + 1.0
        self.vectors = {doc_id: self._vectorize(toks) for doc_id, toks in tokenized.items()}

    def _vectorize(self, tokens: list[str]) -> dict[str, float]:
        tf = Counter(tokens)
        weighted: dict[str, float] = {}
        norm_sq = 0.0
        for term, count in tf.items():
            weight = (1.0 + math.log(count)) * self.idf.get(term, self.oov_idf)
            weighted[term] = weight
            norm_sq += weight * weight
        norm = math.sqrt(norm_sq) or 1.0
        return {term: weight / norm for term, weight in weighted.items()}

    @staticmethod
    def cosine(left: dict[str, float], right: dict[str, float]) -> float:
        if len(left) > len(right):
            left, right = right, left
        return sum(val * right.get(term, 0.0) for term, val in left.items())

    def pairwise_collisions(
        self,
        error_threshold: float = COLLISION_ERROR_THRESHOLD,
        warn_threshold: float = COLLISION_WARN_THRESHOLD,
        user_only_ids: set[str] | frozenset[str] = frozenset(),
    ) -> tuple[list[Collision], list[Collision]]:
        keys = sorted(self.vectors)
        errors: list[Collision] = []
        warns: list[Collision] = []
        for idx, left_id in enumerate(keys):
            left_vec = self.vectors[left_id]
            for right_id in keys[idx + 1 :]:
                if left_id in user_only_ids and right_id in user_only_ids:
                    continue
                sim = self.cosine(left_vec, self.vectors[right_id])
                if sim >= error_threshold:
                    errors.append(Collision(sim, left_id, right_id))
                elif sim >= warn_threshold:
                    warns.append(Collision(sim, left_id, right_id))
        errors.sort(key=lambda c: (-c.similarity, c.left, c.right))
        warns.sort(key=lambda c: (-c.similarity, c.left, c.right))
        return errors, warns

    def rank(self, query: str) -> list[tuple[float, str]]:
        query_vec = self._vectorize(tokenize(query))
        scored = [(self.cosine(query_vec, vec), doc_id) for doc_id, vec in self.vectors.items()]
        scored.sort(key=lambda item: (-item[0], item[1]))
        return scored


class Tier1StructuralTests(unittest.TestCase):
    def test_frontmatter_parity_body_guards_and_sibling_links_across_plugins(self):
        for plugin_name, skills_dir in PLUGIN_SKILL_ROOTS:
            with self.subTest(plugin=plugin_name):
                errors = validate_skill_tree(skills_dir)
                self.assertEqual(errors, [], "\n".join(errors))
        for skills_dir in STANDALONE_ROOTS:
            with self.subTest(root=skills_dir.name):
                # A vendored skill can have a nested `metadata:` block.
                errors = validate_skill_tree(skills_dir, allow_nested=True)
                self.assertEqual(errors, [], "\n".join(errors))

    def test_model_invocable_descriptions_of_all_roots_stay_within_one_budget(self):
        chars = {
            root.relative_to(ROOT): audit_skills(root)["model_invocable_description_chars"]
            for root in (BYTE_STACK_SKILLS, ARCH_SKILLS, *STANDALONE_ROOTS)
        }
        self.assertLess(sum(chars.values()), ALL_ROOTS_MODEL_BUDGET, chars)

    def test_every_skill_in_the_repository_is_in_a_checked_root(self):
        roots = {BYTE_STACK_SKILLS, ARCH_SKILLS, *STANDALONE_ROOTS}
        for base in (ROOT / "plugins", ROOT / "skills"):
            for skill_md in base.rglob("SKILL.md"):
                self.assertIn(skill_md.parent.parent, roots, skill_md)

    def test_nested_frontmatter_is_read_only_where_it_is_allowed(self):
        text = "---\nname: x\nmetadata:\n  author: someone\n  version: \"1\"\ndescription: X.\n---\nBody.\n"
        with self.assertRaisesRegex(ValueError, "unexpected indented YAML line"):
            parse_skill_frontmatter(text)
        meta, body = parse_skill_frontmatter(text, allow_nested=True)
        self.assertEqual(meta, {"name": "x", "metadata": {"author": "someone", "version": "1"}, "description": "X."})
        self.assertEqual(body, "Body.")
        for bad in ("metadata:\n  - a\n  b: c", "metadata:\n  b: c\n  - a", "name2: x\n  b: c"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_skill_frontmatter(f"---\nname: x\n{bad}\n---\n", allow_nested=True)

    def test_the_audit_runs_the_program_for_this_computer(self):
        with tempfile.TemporaryDirectory() as tmp:
            for folder in ("linux-x86_64", "linux-aarch64", "darwin-aarch64"):
                (Path(tmp) / folder).mkdir()
                (Path(tmp) / folder / "byte-stack").touch()
            for system, machine, folder in (
                ("Linux", "x86_64", "linux-x86_64"),
                ("Linux", "aarch64", "linux-aarch64"),
                ("Darwin", "arm64", "darwin-aarch64"),
                ("Darwin", "x86_64", None),
            ):
                with (
                    self.subTest(system=system, machine=machine),
                    mock.patch("platform.system", return_value=system),
                    mock.patch("platform.machine", return_value=machine),
                ):
                    if folder is None:
                        with self.assertRaisesRegex(FileNotFoundError, "darwin-x86_64/byte-stack"):
                            host_program(Path(tmp))
                    else:
                        self.assertEqual(host_program(Path(tmp)), Path(tmp) / folder / "byte-stack")

    def test_each_rule_of_the_shipped_audit_reaches_the_skill_checks(self):
        # The unit tests in crates/byte-stack-cli/src/audit/checks.rs cover the hostile forms of each rule.
        model, manual = (f"disable-model-invocation: {value}\n" for value in ("false", "true"))
        interface = 'interface:\n  display_name: "D"\n  short_description: "S"\n  default_prompt: "P"\n'
        allow, block = (interface + f"policy:\n  allow_implicit_invocation: {value}\n" for value in ("true", "false"))
        use = "Sort files. Use when asked to sort."
        cases = {
            # name: description, mode line, openai.yaml, the one expected error or None
            "good-model": (use, model, allow, None),
            "good-manual": ("Sort files. Manual only (/good-manual).", manual, block, None),
            "no-mode": (use, "", allow, "does not set `disable-model-invocation`"),
            "quoted-mode": (use, 'disable-model-invocation: "false"\n', allow, "does not set `disable-model-invocation`"),
            "no-metadata": (use, model, None, "has no `agents/openai.yaml`"),
            "no-interface": (use, model, allow.removeprefix(interface), "has no `interface` block"),
            "empty-name": (use, model, allow.replace('"D"', '""'), "has no text for `display_name`"),
            "mismatch": (use, model, block, "`policy.allow_implicit_invocation` is not `true`"),
            "no-trigger": ("Sort files.", model, allow, "has no trigger phrase"),
            "command": ("Sort. Use for /command.", model, allow, "names a slash command"),
            "no-ending": ("Sort files.", manual, block, "does not end with `Manual only (/no-ending).`"),
            "manual-trigger": ("Use to sort. Manual only (/manual-trigger).", manual, block, "has a trigger phrase"),
            "at-limit": ("Use when " + "x" * 241, model, allow, None),
            "over-limit": ("Use when " + "x" * 242, model, allow, "Description is 251 characters"),
            "swarm": (use, model, allow, "is a command that a host already has"),
        }

        def errors_for(cases: dict[str, tuple[str, str, str | None, str | None]]) -> list[str]:
            with tempfile.TemporaryDirectory() as tmp:
                for name, (desc, mode, codex, _) in cases.items():
                    skill = Path(tmp) / name
                    (skill / "agents").mkdir(parents=True)
                    front = f"---\nname: {name}\ndescription: {json.dumps(desc)}\n{mode}---\nBody.\n"
                    (skill / "SKILL.md").write_text(front, encoding="utf-8")
                    if codex is not None:
                        (skill / "agents/openai.yaml").write_text(codex, encoding="utf-8")
                return validate_skill_tree(Path(tmp))

        errors = errors_for(cases)
        for name, (*_, expected) in cases.items():
            with self.subTest(name=name):
                found = [error for error in errors if error.startswith(f"{name}/")]
                self.assertEqual(len(found), expected is not None, found)
                self.assertIn(expected or "", "".join(found))

        # 21 descriptions of 250 characters are over both budgets of a plugin.
        over = errors_for({f"skill-{number}": cases["at-limit"] for number in range(21)})
        self.assertEqual(len(over), 2, over)
        self.assertIn("Model-invocable description text is 5250 characters (budget 3000)", over[0])
        self.assertIn("Total description text is 5250 characters", over[1])

    def test_expected_byte_stack_user_only_skills_and_council_review_description(self):
        actual_user_only: set[str] = set()
        for skill_md in sorted(BYTE_STACK_SKILLS.glob("*/SKILL.md")):
            meta, _ = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"), str(skill_md))
            if meta.get("disable-model-invocation") is True:
                actual_user_only.add(skill_md.parent.name)

        self.assertEqual(EXPECTED_BYTE_STACK_USER_ONLY - actual_user_only, set())

        # The guard reminds the model to write a handoff, so the model must be able to start this one.
        self.assertNotIn("byte-handoff", actual_user_only)

        council_md = BYTE_STACK_SKILLS / "council-review/SKILL.md"
        council_meta, _ = parse_skill_frontmatter(council_md.read_text(encoding="utf-8"), str(council_md))
        self.assertIn("/council-review", str(council_meta.get("description", "")))

    def test_trigger_clauses_and_mutual_negative_exclusions(self):
        sma_md = ARCH_SKILLS / "state-machine-audit/SKILL.md"
        sma_meta, _ = parse_skill_frontmatter(sma_md.read_text(encoding="utf-8"), str(sma_md))
        sma_desc = str(sma_meta.get("description", ""))
        self.assertRegex(
            sma_desc,
            r"\bUse when\b",
            f"state-machine-audit description must include an explicit 'Use when' clause: {sma_desc!r}",
        )

        corpus, _ = load_byte_stack_routing_corpus(BYTE_STACK_SKILLS)
        expected_exclusions = {
            "skill:how": ("investigation",),
            "playbook:investigation.md": ("how",),
            "playbook:session-pickup.md": ("byte-handoff",),
            "skill:byte-handoff": ("session-pickup",),
            "playbook:authoring-a-skill.md": ("eval", "sharpen"),
            "playbook:eval.md": ("authoring-a-skill", "sharpen"),
            "skill:sharpen": ("authoring-a-skill", "eval"),
        }
        for doc_id, targets in expected_exclusions.items():
            with self.subTest(doc_id=doc_id):
                self.assertIn(doc_id, corpus)
                text = corpus[doc_id]
                self.assertRegex(
                    text,
                    NOT_FOR_BOUNDARY,
                    f"{doc_id} trigger must state a 'Not for' exclusion: {text!r}",
                )
                for target in targets:
                    self.assertRegex(
                        text,
                        rf"\(use (?:/?bmode )?{re.escape(target)}\)",
                        f"{doc_id} exclusion must redirect to {target!r}: {text!r}",
                    )

    def test_bmode_reachability_against_documented_allowlist(self):
        for skill_name, reason in BMODE_UNREFERENCED_ALLOWLIST.items():
            self.assertTrue(reason.strip(), f"allowlist entry {skill_name} must document a reason")

        unexpected_orphans, stale_allowlist = check_bmode_reachability(
            BYTE_STACK_SKILLS, BMODE_UNREFERENCED_ALLOWLIST
        )
        self.assertEqual(
            unexpected_orphans,
            [],
            f"Unreferenced byte-stack skills missing from bmode and allowlist: {unexpected_orphans}",
        )
        self.assertEqual(
            stale_allowlist,
            [],
            f"Stale allowlist entries (now referenced in bmode or removed): {stale_allowlist}",
        )

    def test_bmode_skill_references_resolve(self):
        errors = find_unresolved_bmode_skill_refs(BYTE_STACK_SKILLS, ARCH_SKILLS)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_synthetic_broken_sibling_link_fails_checker(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "skills"
            good_dir = skills_dir / "good-skill"
            good_dir.mkdir(parents=True)
            (good_dir / "SKILL.md").write_text(
                "---\n"
                "name: good-skill\n"
                "description: Good skill referencing a missing sibling.\n"
                "---\n\n"
                "See [Missing](../missing/SKILL.md).\n",
                encoding="utf-8",
            )
            refs_dir = good_dir / "references"
            refs_dir.mkdir()
            (refs_dir / "guide.md").write_text(
                "Nested ref to [Missing Nested](../../missing-nested/SKILL.md).\n",
                encoding="utf-8",
            )
            errors = validate_skill_tree(skills_dir)
            self.assertTrue(
                any("../missing/SKILL.md" in err for err in errors),
                f"Expected broken ../missing/SKILL.md error, got: {errors}",
            )
            self.assertTrue(
                any("../../missing-nested/SKILL.md" in err for err in errors),
                f"Expected broken ../../missing-nested/SKILL.md error, got: {errors}",
            )

    def test_synthetic_out_of_tree_sibling_link_fails_checker(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            (outside / "SKILL.md").write_text("# decoy\n", encoding="utf-8")

            skills_dir = base / "skills"
            skill_dir = skills_dir / "demo"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\n"
                "name: demo\n"
                "description: Demo skill with an escaping relative link.\n"
                "---\n\n"
                "See [Outside](../../outside/SKILL.md).\n",
                encoding="utf-8",
            )
            errors = find_broken_sibling_links(skills_dir)
            self.assertTrue(
                any("../../outside/SKILL.md" in err for err in errors),
                f"Expected escaping link error, got: {errors}",
            )

    def test_synthetic_frontmatter_and_guard_violations_fail_checker(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "skills"

            # 1. Name mismatch + empty description
            bad_meta = skills_dir / "bad-meta"
            bad_meta.mkdir(parents=True)
            (bad_meta / "SKILL.md").write_text(
                "---\nname: wrong-name\ndescription: \"\"\n---\nBody.\n",
                encoding="utf-8",
            )

            # 2. Missing agents/openai.yaml for disable-model-invocation: true
            missing_oai = skills_dir / "missing-oai"
            missing_oai.mkdir(parents=True)
            (missing_oai / "SKILL.md").write_text(
                "---\nname: missing-oai\ndescription: User-only skill.\ndisable-model-invocation: true\n---\nBody.\n",
                encoding="utf-8",
            )

            # 2b. Commented-out allow_implicit_invocation: false must still fail
            commented_oai = skills_dir / "commented-oai"
            (commented_oai / "agents").mkdir(parents=True)
            (commented_oai / "SKILL.md").write_text(
                "---\nname: commented-oai\ndescription: User-only skill.\ndisable-model-invocation: true\n---\nBody.\n",
                encoding="utf-8",
            )
            (commented_oai / "agents/openai.yaml").write_text(
                "policy:\n  # allow_implicit_invocation: false\n  allow_implicit_invocation: true\n",
                encoding="utf-8",
            )

            # 3. Reverse parity gap: openai.yaml blocks implicit invocation without SKILL.md flag
            reverse_oai = skills_dir / "reverse-oai"
            (reverse_oai / "agents").mkdir(parents=True)
            (reverse_oai / "SKILL.md").write_text(
                "---\nname: reverse-oai\ndescription: Missing frontmatter flag.\ndisable-model-invocation: false\n---\nBody.\n",
                encoding="utf-8",
            )
            (reverse_oai / "agents/openai.yaml").write_text(
                "policy:\n  allow_implicit_invocation: false\n",
                encoding="utf-8",
            )

            # 4. Body guard phrases without disable-model-invocation: true
            body_guard = skills_dir / "body-guard"
            body_guard.mkdir(parents=True)
            (body_guard / "SKILL.md").write_text(
                "---\nname: body-guard\ndescription: Guarded in body only.\n---\n"
                "Only the user starts this skill.\n",
                encoding="utf-8",
            )
            never_self = skills_dir / "never-self"
            never_self.mkdir(parents=True)
            (never_self / "SKILL.md").write_text(
                "---\nname: never-self\ndescription: Guarded by never-start phrase.\n---\n"
                "Never start it yourself.\n",
                encoding="utf-8",
            )

            # 5. Malformed YAML frontmatter (unterminated quote & unquoted mapping colon)
            malformed = skills_dir / "malformed"
            malformed.mkdir(parents=True)
            (malformed / "SKILL.md").write_text(
                "---\nname: malformed\ndescription: \"unterminated\n---\nBody.\n",
                encoding="utf-8",
            )
            unquoted_colon = skills_dir / "unquoted-colon"
            unquoted_colon.mkdir(parents=True)
            (unquoted_colon / "SKILL.md").write_text(
                "---\nname: unquoted-colon\ndescription: Apply when: context fills up.\n---\nBody.\n",
                encoding="utf-8",
            )

            # 6. Top-level allow_implicit_invocation: false outside policy: must fail
            unnested_oai = skills_dir / "unnested-oai"
            (unnested_oai / "agents").mkdir(parents=True)
            (unnested_oai / "SKILL.md").write_text(
                "---\nname: unnested-oai\ndescription: User-only skill.\ndisable-model-invocation: true\n---\nBody.\n",
                encoding="utf-8",
            )
            (unnested_oai / "agents/openai.yaml").write_text(
                "allow_implicit_invocation: false\n",
                encoding="utf-8",
            )

            errors = validate_skill_tree(skills_dir)
            joined = "\n".join(errors)
            self.assertIn("bad-meta: frontmatter name 'wrong-name' does not match directory name", joined)
            self.assertIn("bad-meta: frontmatter description must be a non-empty string", joined)
            self.assertIn("missing-oai/SKILL.md: The skill has no `agents/openai.yaml`", joined)
            self.assertIn("commented-oai/agents/openai.yaml: `policy.allow_implicit_invocation` is not `false`", joined)
            self.assertIn("unnested-oai/agents/openai.yaml: `policy.allow_implicit_invocation` is not `false`", joined)
            self.assertIn("reverse-oai/agents/openai.yaml: `policy.allow_implicit_invocation` is not `true`", joined)
            self.assertIn("body-guard: SKILL.md body contains a user-only invocation guard phrase", joined)
            self.assertIn("never-self: SKILL.md body contains a user-only invocation guard phrase", joined)
            self.assertIn("malformed: unterminated double-quoted YAML value", joined)
            self.assertIn("unquoted-colon: unquoted YAML scalar", joined)

    def test_synthetic_orphan_skill_fails_reachability_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "skills"
            bmode_dir = skills_dir / "bmode"
            (bmode_dir / "playbooks").mkdir(parents=True)
            (bmode_dir / "SKILL.md").write_text(
                "---\nname: bmode\ndescription: Router.\ndisable-model-invocation: true\n---\n"
                "Use referenced-skill here.\n",
                encoding="utf-8",
            )
            (bmode_dir / "playbooks/bug-fix.md").write_text(
                "Use when: fixing a bug.\nCheck out the correct branch first and run the repo init script.\n",
                encoding="utf-8",
            )
            for name in ("referenced-skill", "orphan-skill", "correct", "init"):
                sdir = skills_dir / name
                sdir.mkdir(parents=True)
                (sdir / "SKILL.md").write_text(
                    f"---\nname: {name}\ndescription: Desc for {name}.\n---\nBody.\n",
                    encoding="utf-8",
                )

            orphans, stale = check_bmode_reachability(
                skills_dir,
                {
                    "referenced-skill": "stale entry",
                    "correct": "user-only skill; ordinary English 'correct' must not trigger reachability",
                    "init": "user-only skill; ordinary English 'init' must not trigger reachability",
                },
            )
            self.assertEqual(orphans, ["orphan-skill"])
            self.assertEqual(stale, ["referenced-skill"])

    def test_bmode_reachability_skips_only_python_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "skills"
            refs = skills_dir / "bmode/references"
            briefs = refs / "briefs"
            briefs.mkdir(parents=True)
            (skills_dir / "bmode/SKILL.md").touch()
            (skills_dir / "linked-skill").mkdir()
            (skills_dir / "linked-skill/SKILL.md").touch()
            (briefs / "guide.txt").write_text("Use linked-skill.", encoding="utf-8")

            baseline = check_bmode_reachability(skills_dir, {})
            self.assertEqual(baseline, ([], []))

            cache = briefs / "__pycache__"
            cache.mkdir()
            (cache / "x.cpython-312.pyc").write_bytes(b"\xff\xfe\x00")
            (cache / "extra").write_bytes(b"\xff")
            (refs / "x.pyc").write_bytes(b"\xff")
            (refs / "x.pyo").write_bytes(b"\xff")
            self.assertEqual(check_bmode_reachability(skills_dir, {}), baseline)

            (refs / "bad.md").write_bytes(b"\xff")
            with self.assertRaises(UnicodeDecodeError):
                check_bmode_reachability(skills_dir, {})

    def test_synthetic_unresolved_skill_ref_fails_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            byte_stack_dir = root / "byte-stack/skills"
            arch_skills_dir = root / "arch-skills/skills"
            bmode_dir = byte_stack_dir / "bmode"
            (bmode_dir / "playbooks").mkdir(parents=True)

            for name in ("bmode", "how", "swarm", "blast-radius", "principle-not-a-card"):
                sdir = byte_stack_dir / name
                sdir.mkdir(parents=True, exist_ok=True)
                (sdir / "SKILL.md").write_text(
                    f"---\nname: {name}\ndescription: Desc for {name}.\n---\nBody.\n",
                    encoding="utf-8",
                )
            cards = bmode_dir / "references/principles"
            cards.mkdir(parents=True)
            (cards / "principle-fix-root-causes.md").write_text("# Fix root causes\n", encoding="utf-8")
            arch_sdir = arch_skills_dir / "state-machine-audit"
            arch_sdir.mkdir(parents=True)
            (arch_sdir / "SKILL.md").write_text(
                "---\nname: state-machine-audit\ndescription: Desc.\n---\nBody.\n",
                encoding="utf-8",
            )

            (bmode_dir / "SKILL.md").write_text(
                "---\nname: bmode\ndescription: Router.\ndisable-model-invocation: true\n---\n"
                "Delegate to `byte-agent`. Optionally use `arch-skills`. "
                "Apply `principle-fix-root-causes`.\n",
                encoding="utf-8",
            )
            (bmode_dir / "playbooks/good.md").write_text(
                "# Good\n\nUse when: valid references.\n\n"
                "Use `how`, run `blast-radius` or `/blast-radius`, apply `principle-fix-root-causes`, "
                "optionally run `arch-skills:state-machine-audit` if installed, see `good`, or start `/swarm`.\n",
                encoding="utf-8",
            )
            self.assertEqual(find_unresolved_bmode_skill_refs(byte_stack_dir, arch_skills_dir), [])

            (bmode_dir / "playbooks/bug-fix.md").write_text(
                "# Bug fix\n\nUse when: testing typos.\n\n"
                "Apply `principle-fix-root-cause`, principle-bare-typo, `principle-not-a-card` and "
                "`byte-stack:missing-helper`. "
                "Optionally run `arch-skills:state-machines-audit` if installed. "
                "Run `blast-radious` or `/typo-skill`, use `howw`, or start `/swrm`.\n",
                encoding="utf-8",
            )
            errors = find_unresolved_bmode_skill_refs(byte_stack_dir, arch_skills_dir)
            joined = "\n".join(errors)
            self.assertIn("playbooks/bug-fix.md: unresolved principle card 'principle-fix-root-cause'", joined)
            self.assertIn("playbooks/bug-fix.md: unresolved principle card 'principle-bare-typo'", joined)
            self.assertIn("playbooks/bug-fix.md: unresolved principle card 'principle-not-a-card'", joined)
            self.assertIn("playbooks/bug-fix.md: unresolved byte-stack reference 'byte-stack:missing-helper'", joined)
            self.assertIn("playbooks/bug-fix.md: unresolved arch-skills reference 'arch-skills:state-machines-audit'", joined)
            self.assertIn("playbooks/bug-fix.md: unresolved skill or playbook reference 'blast-radious'", joined)
            self.assertIn("playbooks/bug-fix.md: unresolved skill or playbook reference 'typo-skill'", joined)
            self.assertIn("playbooks/bug-fix.md: unresolved one-word skill or playbook reference 'howw'", joined)
            self.assertIn("playbooks/bug-fix.md: unresolved one-word skill or playbook reference 'swrm'", joined)
            self.assertEqual(len(errors), 9, joined)


class CustomDuplicateTests(unittest.TestCase):
    def test_the_context_guard_is_one_principle_card(self):
        meta, _ = parse_skill_frontmatter(CONTEXT_GUARD_CARD.read_text(encoding="utf-8"), str(CONTEXT_GUARD_CARD))
        self.assertTrue(meta.get("use-when"))
        self.assertNotIn("keep-context-lean", BMODE_SKILL.read_text(encoding="utf-8"))

    def test_principles_are_cards_with_a_trigger_and_not_skills(self):
        self.assertEqual(list(BYTE_STACK_SKILLS.glob("principle-*")), [])
        cards = sorted(PRINCIPLE_CARDS.iterdir())
        self.assertTrue(cards)
        listed = run_assets(LAUNCH, "list", "references")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        for card in cards:
            with self.subTest(card=card.name):
                self.assertRegex(card.name, r"\Aprinciple-[a-z0-9-]+\.md\Z")
                meta, body = parse_skill_frontmatter(card.read_text(encoding="utf-8"), str(card))
                self.assertEqual(set(meta), {"use-when"})
                self.assertTrue(body.strip())
                self.assertIn(f"principles/{card.name}\t{meta['use-when']}", listed.stdout)

    def test_no_unguarded_duplicate_between_custom_and_byte_stack(self):
        findings = find_unguarded_custom_duplicates(CUSTOM_SKILLS, BYTE_STACK_SKILLS)
        self.assertEqual(findings, [], "\n".join(findings))

    def test_duplicate_detector_catches_unguarded_overlap_and_allows_not_for(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            custom = root / "Custom"
            bundled = root / "byte-stack"

            (bundled / "principle-guard-the-context-window").mkdir(parents=True)
            (bundled / "principle-guard-the-context-window/SKILL.md").write_text(
                '---\nname: principle-guard-the-context-window\ndescription: "Guard context."\n---\n',
                encoding="utf-8",
            )

            (custom / "keep-context-lean").mkdir(parents=True)
            (custom / "keep-context-lean/SKILL.md").write_text(
                '---\nname: keep-context-lean\ndescription: "Read many files while keeping context lean."\n---\n',
                encoding="utf-8",
            )
            (custom / "principle-guard-the-context-window").mkdir(parents=True)
            (custom / "principle-guard-the-context-window/SKILL.md").write_text(
                '---\nname: principle-guard-the-context-window\ndescription: "Duplicate name."\n---\n',
                encoding="utf-8",
            )
            findings = find_unguarded_custom_duplicates(custom, bundled)
            self.assertEqual(len(findings), 2, findings)

            (custom / "changelog-helper").mkdir(parents=True)
            (custom / "changelog-helper/SKILL.md").write_text(
                '---\nname: changelog-helper\ndescription: "Hand the changelog scan to a subagent."\n---\n',
                encoding="utf-8",
            )

            (custom / "keep-context-lean/SKILL.md").write_text(
                '---\nname: keep-context-lean\ndescription: "Read many files. Not for byte-stack sessions."\n---\n',
                encoding="utf-8",
            )
            (custom / "principle-guard-the-context-window/SKILL.md").write_text(
                '---\nname: principle-guard-the-context-window\ndescription: "Not for byte-stack sessions."\n---\n',
                encoding="utf-8",
            )
            findings_after = find_unguarded_custom_duplicates(custom, bundled)
            self.assertEqual(len(findings_after), 1, findings_after)
            self.assertIn("name overlap:", findings_after[0])


class Tier2RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.corpus, cls.user_only_ids = load_byte_stack_routing_corpus(BYTE_STACK_SKILLS)
        cls.index = TfidfRoutingIndex(cls.corpus)

    def test_corpus_loads_all_byte_stack_skills_and_bmode_playbooks(self):
        skill_count = len(list(BYTE_STACK_SKILLS.glob("*/SKILL.md")))
        playbook_count = len(list((BYTE_STACK_SKILLS / "bmode/playbooks").glob("*.md")))
        custom_count = len(list(CUSTOM_SKILLS.glob("*/SKILL.md"))) if CUSTOM_SKILLS.is_dir() else 0
        self.assertGreater(skill_count, 0)
        self.assertGreater(playbook_count, 0)
        self.assertGreater(custom_count, 0)
        self.assertEqual(len(self.corpus), skill_count + playbook_count + custom_count)
        for doc_id, vec in self.index.vectors.items():
            self.assertTrue(vec, f"Empty TF-IDF vector for {doc_id}")

    def test_pairwise_description_collisions(self):
        errors, warns = self.index.pairwise_collisions(user_only_ids=self.user_only_ids)
        for warn in warns:
            warnings.warn(
                f"Tier-2 routing collision warning (>= {COLLISION_WARN_THRESHOLD:.2f}): "
                f"{warn.left} <-> {warn.right} ({warn.similarity:.4f})",
                UserWarning,
                stacklevel=1,
            )
        self.assertEqual(
            errors,
            [],
            "Pairwise description cosine similarity reached error threshold "
            f"(>= {COLLISION_ERROR_THRESHOLD:.2f}): "
            + ", ".join(f"{c.left} <-> {c.right} ({c.similarity:.4f})" for c in errors),
        )

    def test_synthetic_duplicated_description_fails_collision_check(self):
        synthetic = dict(self.corpus)
        synthetic["skill:duplicate-copy"] = synthetic["skill:blast-radius"]
        idx = TfidfRoutingIndex(synthetic)
        errors, _ = idx.pairwise_collisions()
        self.assertTrue(
            any(
                {c.left, c.right} == {"skill:duplicate-copy", "skill:blast-radius"}
                and c.similarity >= COLLISION_ERROR_THRESHOLD
                for c in errors
            ),
            f"Expected duplicated description collision error (>= 0.75), got: {errors}",
        )

        # Verify threshold separation: moderate overlap warns without failing, distinct neither warns nor fails.
        mini_docs = {
            "skill:alpha": "audit database schema migrations during rollout retries safely",
            "skill:beta": "audit database schema migrations during rollout validation checks",
            "skill:gamma": "render visual interface screenshots across viewport changes",
        }
        mini_idx = TfidfRoutingIndex(mini_docs)
        mini_errors, mini_warns = mini_idx.pairwise_collisions()
        self.assertEqual(mini_errors, [])
        self.assertTrue(
            any({c.left, c.right} == {"skill:alpha", "skill:beta"} for c in mini_warns),
            f"Expected warning-band overlap between alpha and beta, got warns={mini_warns}",
        )
        self.assertFalse(
            any("skill:gamma" in (c.left, c.right) for c in mini_warns),
            f"Unexpected collision warning involving distinct skill:gamma: {mini_warns}",
        )

    def test_golden_positive_routing_fixtures(self):
        rank_one_hits = 0
        for fixture in GOLDEN_POSITIVE_FIXTURES:
            with self.subTest(owner=fixture.expected_owner, query=fixture.query):
                self.assertIn(fixture.expected_owner, self.corpus)
                ranked = self.index.rank(fixture.query)
                positions = {doc_id: (pos, score) for pos, (score, doc_id) in enumerate(ranked, 1)}
                actual_rank, actual_score = positions[fixture.expected_owner]
                top_preview = [(doc_id, round(score, 4)) for score, doc_id in ranked[:5]]
                self.assertGreater(actual_score, 0.0, f"Zero score for {fixture.expected_owner}: {top_preview}")
                self.assertLessEqual(
                    actual_rank,
                    fixture.max_rank,
                    f"Expected {fixture.expected_owner} within top {fixture.max_rank}, "
                    f"got rank #{actual_rank} (score={actual_score:.4f}); top-5={top_preview}",
                )
                if actual_rank == 1:
                    rank_one_hits += 1

        rank_one_rate = rank_one_hits / len(GOLDEN_POSITIVE_FIXTURES)
        self.assertGreaterEqual(
            rank_one_rate,
            0.80,
            f"Tier-2 rank-1 rate fell below 80%: {rank_one_hits}/{len(GOLDEN_POSITIVE_FIXTURES)}",
        )

    def test_golden_negative_near_miss_fixtures(self):
        for fixture in GOLDEN_NEGATIVE_FIXTURES:
            with self.subTest(
                forbidden=fixture.forbidden_owner,
                expected=fixture.expected_owner,
                query=fixture.query,
            ):
                self.assertIn(fixture.forbidden_owner, self.corpus)
                self.assertIn(fixture.expected_owner, self.corpus)
                ranked = self.index.rank(fixture.query)
                top1_score, top1_owner = ranked[0]
                positions = {doc_id: (pos, score) for pos, (score, doc_id) in enumerate(ranked, 1)}
                expected_rank, expected_score = positions[fixture.expected_owner]
                forbidden_rank, forbidden_score = positions[fixture.forbidden_owner]

                self.assertGreater(
                    forbidden_score,
                    0.0,
                    f"Negative near-miss fixture is vacuous: {fixture.forbidden_owner} scored 0.0",
                )
                self.assertNotEqual(
                    top1_owner,
                    fixture.forbidden_owner,
                    f"Near-miss prompt misrouted to {fixture.forbidden_owner} at rank #1 "
                    f"(score={top1_score:.4f})",
                )
                self.assertLess(
                    expected_rank,
                    forbidden_rank,
                    f"Expected {fixture.expected_owner} (#{expected_rank}, {expected_score:.4f}) "
                    f"to outrank {fixture.forbidden_owner} (#{forbidden_rank}, {forbidden_score:.4f})",
                )

    def test_determinism_and_python39_syntax(self):
        second_corpus, second_user_only = load_byte_stack_routing_corpus(BYTE_STACK_SKILLS)
        second = TfidfRoutingIndex(second_corpus)
        self.assertEqual(
            self.index.pairwise_collisions(user_only_ids=self.user_only_ids),
            second.pairwise_collisions(user_only_ids=second_user_only),
        )
        for fixture in GOLDEN_POSITIVE_FIXTURES:
            self.assertEqual(self.index.rank(fixture.query)[:5], second.rank(fixture.query)[:5])


class UntrustedContentRoutingTests(unittest.TestCase):
    def test_untrusted_content_lives_as_reference_and_visual_parity_links_it(self):
        ref_path = BYTE_STACK_SKILLS / "bmode/references/untrusted-content.md"
        self.assertTrue(ref_path.is_file(), f"missing reference: {ref_path}")
        self.assertFalse((BYTE_STACK_SKILLS / "untrusted-content").exists())

        visual_parity = (BYTE_STACK_SKILLS / "bmode/playbooks/visual-parity.md").read_text(encoding="utf-8")
        self.assertIn("references/untrusted-content.md", visual_parity)


class CustomSkillRoutingTests(unittest.TestCase):
    def test_custom_skills_pass_tier1_structural_validation(self):
        errors = validate_skill_tree(CUSTOM_SKILLS)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_custom_accessibility_audit_included_and_routable(self):
        corpus, _ = load_byte_stack_routing_corpus(BYTE_STACK_SKILLS, CUSTOM_SKILLS)
        self.assertIn("custom:accessibility-audit", corpus)
        index = TfidfRoutingIndex(corpus)
        ranked = index.rank(
            "run a live WCAG 2.2 AA accessibility audit with axe-core and pa11y against a running URL"
        )
        self.assertEqual(ranked[0][1], "custom:accessibility-audit", ranked[:5])

    def test_custom_security_hardening_included_and_routable(self):
        corpus, _ = load_byte_stack_routing_corpus(BYTE_STACK_SKILLS, CUSTOM_SKILLS)
        self.assertIn("custom:security-hardening", corpus)
        index = TfidfRoutingIndex(corpus)
        ranked = index.rank(
            "apply implementation-time security hardening for trust-boundary threat modeling, "
            "derived-path destructive checks, SSRF DNS and redirect controls, and lockfile install-script gating"
        )
        self.assertEqual(ranked[0][1], "custom:security-hardening", ranked[:5])
        for query in (
            "fetch a user-supplied webhook URL from the server without SSRF",
            "threat model the trust boundaries before writing this handler",
        ):
            self.assertEqual(index.rank(query)[0][1], "custom:security-hardening", query)
        unrelated = index.rank("check what this patch could break beyond the diff")
        self.assertEqual(unrelated[0][1], "skill:blast-radius", unrelated[:5])

    def test_synthetic_custom_skill_collision_fails_tfidf_check(self):
        base_corpus, _ = load_byte_stack_routing_corpus(BYTE_STACK_SKILLS, custom_dir=None)
        target_desc = base_corpus["skill:blast-radius"]
        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp) / "Custom"
            dup_dir = custom_dir / "duplicate-custom"
            dup_dir.mkdir(parents=True)
            (dup_dir / "SKILL.md").write_text(
                f'---\nname: duplicate-custom\ndescription: {json.dumps(target_desc)}\n---\n\nBody.\n',
                encoding="utf-8",
            )
            corpus, user_only = load_byte_stack_routing_corpus(BYTE_STACK_SKILLS, custom_dir=custom_dir)
            index = TfidfRoutingIndex(corpus)
            errors, _ = index.pairwise_collisions(user_only_ids=user_only)
            self.assertTrue(
                any(
                    {c.left, c.right} == {"custom:duplicate-custom", "skill:blast-radius"}
                    and c.similarity >= COLLISION_ERROR_THRESHOLD
                    for c in errors
                ),
                f"Expected custom-vs-byte-stack collision error (>= {COLLISION_ERROR_THRESHOLD}), got: {errors}",
            )


ALLOWED_SKILL_FRONTMATTER_KEYS = frozenset({
    "name",
    "description",
    "allowed-tools",
    "disable-model-invocation",
    "argument-hint",
    "paths",
})


def find_disallowed_skill_frontmatter_keys(skills_dir: Path) -> list[str]:
    """Return errors for top-level SKILL.md frontmatter keys outside the six-key allowlist."""
    if not skills_dir.is_dir():
        return [f"skills directory does not exist: {skills_dir}"]
    skill_files = sorted(skills_dir.glob("*/SKILL.md"))
    if not skill_files:
        return [f"no SKILL.md files found under {skills_dir}"]

    errors: list[str] = []
    for skill_md in skill_files:
        skill_name = skill_md.parent.name
        try:
            meta, _ = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"), str(skill_md))
        except ValueError as exc:
            errors.append(f"{skill_name}: {exc}")
            continue
        disallowed = sorted(set(meta) - ALLOWED_SKILL_FRONTMATTER_KEYS)
        if disallowed:
            errors.append(
                f"{skill_name}: disallowed top-level SKILL.md frontmatter keys: {', '.join(disallowed)}"
            )
    return errors


class SkillFrontmatterAllowlistTests(unittest.TestCase):
    def test_byte_stack_and_custom_skills_use_allowed_frontmatter_keys_only(self):
        playbook = (BYTE_STACK_SKILLS / "bmode/playbooks/authoring-a-skill.md").read_text(encoding="utf-8")
        for key in sorted(ALLOWED_SKILL_FRONTMATTER_KEYS):
            self.assertIn(f"`{key}:`", playbook)
        for label, skills_dir in (("byte-stack", BYTE_STACK_SKILLS), ("custom", CUSTOM_SKILLS)):
            with self.subTest(scope=label):
                errors = find_disallowed_skill_frontmatter_keys(skills_dir)
                self.assertEqual(errors, [], "\n".join(errors))

    def test_synthetic_vendor_runtime_pins_and_hostile_neighbours_fail(self):
        cases = (
            ("disallowed top-level SKILL.md frontmatter keys: model", "model: claude-sonnet-4-5"),
            ("disallowed top-level SKILL.md frontmatter keys: temperature", "temperature: 0.2"),
            ("disallowed top-level SKILL.md frontmatter keys: max_turns", "max_turns: 10"),
            ("disallowed top-level SKILL.md frontmatter keys: context", "context: fork"),
            ("disallowed top-level SKILL.md frontmatter keys: tools", 'tools: ["Read"]'),
            ("disallowed top-level SKILL.md frontmatter keys: tools", "tools:\n  - Read"),
            ("disallowed top-level SKILL.md frontmatter keys: metadata", 'metadata: "extra"'),
            ("disallowed top-level SKILL.md frontmatter keys: allowed_tools", 'allowed_tools: "Read"'),
            ("disallowed top-level SKILL.md frontmatter keys: path", 'path: "**/*.py"'),
            ("unexpected indented YAML line", "metadata:\n  author: x"),
        )
        for expected, line in cases:
            with self.subTest(expected=expected, line=line):
                with tempfile.TemporaryDirectory() as tmp:
                    skills_dir = Path(tmp) / "skills"
                    skill_dir = skills_dir / "bad-skill"
                    skill_dir.mkdir(parents=True)
                    (skill_dir / "SKILL.md").write_text(
                        "---\n"
                        "name: bad-skill\n"
                        'description: "Skill with disallowed top-level key."\n'
                        f"{line}\n"
                        "---\n\n"
                        "# Bad skill\n",
                        encoding="utf-8",
                    )
                    errors = find_disallowed_skill_frontmatter_keys(skills_dir)
                    self.assertEqual(len(errors), 1, errors)
                    self.assertIn(expected, errors[0])


class PluginEvalsReferenceTests(unittest.TestCase):
    def test_plugin_evals_lives_as_reference_linked_from_eval(self):
        ref_path = BYTE_STACK_SKILLS / "bmode/references/plugin-evals.md"
        self.assertTrue(ref_path.is_file(), f"missing reference: {ref_path}")
        self.assertFalse((BYTE_STACK_SKILLS / "plugin-evals").exists())

        eval_playbook = (BYTE_STACK_SKILLS / "bmode/playbooks/eval.md").read_text(encoding="utf-8")
        self.assertIn("references/plugin-evals.md", eval_playbook)


class ReviewWordsTests(unittest.TestCase):
    """`review-loop` and the reviewer brief name the same severities and verdicts."""

    def words(self, path: Path, pattern: str) -> set[str]:
        """Return the backticked or `|`-separated words of the one passage that `pattern` captures."""
        found = re.findall(pattern, path.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
        self.assertEqual(len(found), 1, f"{path.name}: expected one match for {pattern!r}")
        passage = found[0]
        if "\n" not in passage:
            return {word.strip() for word in passage.split("|")}
        return set(re.findall(r"^\s*(?:[-*] )?`?([\w-]+)`?: ", passage, re.MULTILINE))

    def test_review_loop_and_reviewer_brief_use_the_same_words(self):
        loop = BYTE_STACK_SKILLS / "review-loop/SKILL.md"
        brief = BYTE_STACK_SKILLS / "bmode/references/briefs/reviewer.md"
        lists = {
            "severity": (
                (brief, r"^## Severity[^\n]*\n(.*?)^## "),
                (brief, r"^- \*\*Severity:\*\* ([^\n]+)$"),
                (loop, r"^Severity[^\n]*\n(.*?)^Verdict"),
                (loop, r"^S1 \[([^\]\n]+)\]"),
            ),
            "verdict": (
                (brief, r"^## Verdict[^\n]*\n(.*?)^## "),
                (brief, r"^\*\*Verdict:\*\* ([^\n]+)$"),
                (loop, r"^Verdict[^\n]*\n(.*?)^Reply:"),
                (loop, r"^VERDICT: ([^\n]+)$"),
            ),
        }
        for kind, places in lists.items():
            source, *others = [(path.name, self.words(path, pattern)) for path, pattern in places]
            self.assertTrue(source[1], f"no {kind} words in {source[0]}")
            for name, found in others:
                with self.subTest(kind=kind, file=name):
                    self.assertEqual(found, source[1])
        agreed = re.findall(r"^`<verdict>` is the agreed ([^\n]+)$", loop.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertEqual(len(agreed), 1, "expected one line that says what `<verdict>` is")
        shipped = set(re.findall(r"`([^`]+)`", agreed[0]))
        self.assertTrue(shipped, "the PR line names no verdict")
        self.assertLessEqual(shipped, self.words(brief, r"^\*\*Verdict:\*\* ([^\n]+)$"))


class ReviewLoopFixPassTests(unittest.TestCase):
    """`review-loop` fixes the same fault elsewhere, reruns the probe and tests touched behavior."""

    def test_agree_bullet_names_card_rerun_and_touched_behavior(self):
        text = (BYTE_STACK_SKILLS / "review-loop/SKILL.md").read_text(encoding="utf-8")
        answer = text.split("## 3. Answer findings", 1)[1].split("\n## ", 1)[0]
        agree_matches = re.findall(r"^- Agree:.*?(?=\n- |\n\n|\Z)", answer, re.M | re.S)
        self.assertEqual(len(agree_matches), 1, f"expected one Agree bullet in {answer!r}")
        agree = " ".join(agree_matches[0].split())
        self.assertIn("principle-fix-root-causes", agree)
        commands = re.findall(r'`sh "<bmode directory>/bin/launch\.sh" byte-stack ([^`]+)`', agree)
        self.assertEqual(commands, ["assets resolve references principles/principle-fix-root-causes"])
        # Whole phrases, because single words such as "rerun" survive an edit that reverses the rule.
        for phrase in (
            "Agree: make the smallest fix in every place this change has the same fault (`principle-fix-root-causes`).",
            "Prefer delete or narrow over new lock, cache, helper, or option.",
            "Fix the fault that happened, not faults that might happen.",
            "When the reviewer gives the command or probe that showed the finding, rerun it after the fix: "
            "the finding is `fixed:` only when the fault no longer shows.",
            "Test every behavior the fix touched, and record the rerun and test results in the ledger.",
        ):
            self.assertIn(phrase, agree)

        budget = text.split("## Budget", 1)[1].split("\n## ", 1)[0]
        ledger_matches = re.findall(r"^- Keep a ledger:.*?(?=\n- |\n\n|\Z)", budget, re.M | re.S)
        self.assertEqual(len(ledger_matches), 1)
        self.assertIn("For a fix, evidence includes the rerun and test results.", " ".join(ledger_matches[0].split()))

        next_round = " ".join(text.split("## 4. Next round", 1)[1].split("\n## ", 1)[0].split())
        self.assertIn("(`fixed:` with rerun and test results, `disagree:` with evidence, `declined:` with reason)", next_round)

        proc = run_assets(LAUNCH, *commands[0].split()[1:])
        self.assertEqual(proc.returncode, 0, proc.stderr)


class PlaybookMetadataTests(unittest.TestCase):
    def test_bundled_playbooks_expand_strict_and_obey_metadata_invariants(self):
        playbooks_dir = BYTE_STACK_SKILLS / "bmode/playbooks"
        for playbook in sorted(playbooks_dir.glob("*.md")):
            with self.subTest(playbook=playbook.name):
                head = playbook.read_text(encoding="utf-8").split("---\n")[1]
                meta = dict(line.split(": ", 1) for line in head.splitlines())
                self.assertNotIn("use-when", meta, f"{playbook.name} must omit use-when from frontmatter")

                skills, principles, companions = (
                    [name.strip() for name in meta.get(field, "").split(",") if name.strip()]
                    for field in ("skills", "principles", "optional-companions")
                )

                self.assertLessEqual(len(skills), 3, f"{playbook.name} declares {len(skills)} core skills (cap 3)")
                for ref in (*skills, *principles):
                    self.assertFalse(
                        ref.startswith("arch-skills:"),
                        f"{playbook.name} must place {ref} in optional-companions",
                    )

                proc = run_assets(LAUNCH, "expand", "playbooks", playbook.stem, "--strict")
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                lines = proc.stdout.splitlines()
                self.assertEqual(lines[0], f"bundled\t{playbook}")
                expected_count = len(skills) + len(principles) + len(companions)
                self.assertEqual(len(lines) - 1, expected_count, lines)
                for row_line in lines[1:]:
                    section, ref, status, skill_path = row_line.split("\t")
                    self.assertIn(section, ("skills", "principles", "optional-companions"))
                    self.assertEqual(status, "installed", row_line)
                    self.assertTrue(Path(skill_path).is_file(), f"missing SKILL.md for {ref}: {skill_path}")

    def test_the_files_that_a_playbook_requires_stay_within_the_byte_limit(self):
        self.assertEqual(playbook_size_problems(LAUNCH), [])

    def test_a_required_skill_of_another_plugin_hides_no_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "plugins/byte-stack"
            shutil.copytree(ROOT / "plugins/byte-stack", plugin)
            launch = plugin / LAUNCH.relative_to(ROOT / "plugins/byte-stack")
            path = plugin / "skills/bmode/playbooks/refactoring.md"
            text = path.read_text(encoding="utf-8")
            foreign = re.sub(r"(?m)^skills:", "skills: arch-skills:state-machine-audit,", text, count=1)
            self.assertNotEqual(foreign, text)
            uncounted = ("refactoring.md: The playbook requires `arch-skills:state-machine-audit`, "
                         "and an audit can't count the bytes of another plugin.")
            path.write_text(foreign, encoding="utf-8")
            self.assertEqual(playbook_size_problems(launch), [uncounted])
            path.write_text(foreign + "x" * 3_000, encoding="utf-8")
            self.assertIn(uncounted, playbook_size_problems(launch))
            self.assertGreater(oversized_playbooks(launch).get("refactoring.md", 0), 17_000)

    def test_the_audit_counts_the_bytes_that_expand_loads_for_every_playbook(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugins = Path(tmp) / "plugins"
            for name in ("byte-stack", "arch-skills"):
                shutil.copytree(ROOT / "plugins" / name, plugins / name)
            launch = plugins / LAUNCH.relative_to(ROOT / "plugins")
            playbooks = sorted((plugins / "byte-stack/skills/bmode/playbooks").glob("*.md"))
            # The audit names only a playbook that is over its limit, so each one gets more text.
            for path in playbooks:
                path.write_text(path.read_text(encoding="utf-8") + "x" * 20_000, encoding="utf-8")
            for prefix in ("", "byte-stack:"):
                with self.subTest(prefix=prefix):
                    for path in playbooks:
                        text = re.sub(
                            r"(?m)^((?:skills|principles):)(.*)$",
                            lambda row: row[1] + re.sub(r"(?<![\w:-])(?=[a-z])", prefix, row[2]),
                            path.read_text(encoding="utf-8"), count=2,
                        )
                        path.write_text(text, encoding="utf-8")
                    loaded = {}
                    for path in playbooks:
                        expanded = run_assets(launch, "expand", "playbooks", path.stem, "--strict")
                        self.assertEqual(expanded.returncode, 0, expanded.stderr)
                        rows = [row.split("\t") for row in expanded.stdout.splitlines()]
                        self.assertTrue(all(row[1].startswith(prefix) for row in rows[1:] if row[0] in ("skills", "principles")))
                        files = [row[-1] for row in rows if row[0] != "optional-companions"]
                        loaded[path.name] = sum(Path(file).stat().st_size for file in files)
                    self.assertEqual(oversized_playbooks(launch), loaded)

    def test_verification_baseline_is_stated_once_in_bmode(self):
        self.assertIn("`references/principles/principle-prove-it-works.md` says", BMODE_SKILL.read_text(encoding="utf-8"))
        for playbook in sorted((BYTE_STACK_SKILLS / "bmode/playbooks").glob("*.md")):
            head = playbook.read_text(encoding="utf-8").split("---\n")[1]
            self.assertNotIn("principle-prove-it-works", head, playbook.name)

    def test_every_named_workflow_is_bundled(self):
        named = set()
        for path in BYTE_STACK_SKILLS.rglob("*.md"):
            named.update(re.findall(r"`(?:<bmode directory>/)?workflows/([a-z0-9-]+\.md)`", path.read_text(encoding="utf-8")))
        self.assertLessEqual({"merge-gate.md", "manifest-drift.md"}, named)
        for key in sorted(named):
            with self.subTest(workflow=key):
                proc = run_assets(LAUNCH, "resolve", "workflows", key)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_bmode_skill_wires_step2_to_expand_within_line_cap(self):
        text = BMODE_SKILL.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 70)
        self.assertIn('bin/launch.sh" byte-stack assets expand playbooks "<key>"', text)
        self.assertIn('bin/launch.sh" byte-stack assets resolve <kind> "<key>"', text)


if __name__ == "__main__":
    unittest.main()
