"""Routing and deduplication checks between skills/Custom/ and plugins/byte-stack/skills/."""
from pathlib import Path
import re
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CUSTOM_SKILLS = ROOT / "skills/Custom"
BYTE_STACK_SKILLS = ROOT / "plugins/byte-stack/skills"
BMODE_SKILL = BYTE_STACK_SKILLS / "bmode/SKILL.md"
CONTEXT_GUARD_SKILL = BYTE_STACK_SKILLS / "principle-guard-the-context-window/SKILL.md"

CONTEXT_GUARD_SIGNALS = re.compile(
    r"\b(context window|keep.*context.*lean|read many files|bulk read)\b",
    re.IGNORECASE,
)
NOT_FOR_BOUNDARY = re.compile(r"\bnot for\b", re.IGNORECASE)


def parse_frontmatter(path):
    """Return top-level scalar fields from a SKILL.md YAML frontmatter block."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"missing YAML frontmatter in {path}")
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        if line.startswith((" ", "\t", "-")):
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        cleaned = value.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
            cleaned = cleaned[1:-1]
        fields[key.strip()] = cleaned
    raise ValueError(f"unterminated YAML frontmatter in {path}")


def load_skills(skills_dir):
    if not skills_dir.exists():
        return []
    records = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        meta = parse_frontmatter(skill_md)
        records.append({
            "path": skill_md,
            "dir_name": skill_md.parent.name,
            "name": meta.get("name", ""),
            "description": meta.get("description", ""),
        })
    return records


def find_unguarded_duplicates(custom_dir, byte_stack_dir):
    """Return descriptions of unguarded duplicates between custom_dir and byte_stack_dir."""
    byte_stack = load_skills(byte_stack_dir)
    byte_stack_names = {s["name"] for s in byte_stack} | {s["dir_name"] for s in byte_stack}
    findings = []
    for skill in load_skills(custom_dir):
        if skill["name"] in byte_stack_names or skill["dir_name"] in byte_stack_names:
            findings.append(f"name overlap: {skill['path']}")
        elif CONTEXT_GUARD_SIGNALS.search(skill["description"]):
            if NOT_FOR_BOUNDARY.search(skill["description"]):
                continue
            findings.append(f"context-guard overlap: {skill['path']}")
    return findings


class ByteStackRoutingTests(unittest.TestCase):
    def test_bmode_routes_context_guard_to_single_canonical_skill(self):
        self.assertTrue(CONTEXT_GUARD_SKILL.is_file())
        meta = parse_frontmatter(CONTEXT_GUARD_SKILL)
        self.assertEqual(meta.get("name"), "principle-guard-the-context-window")
        self.assertTrue(meta.get("description"))

        bmode_text = BMODE_SKILL.read_text(encoding="utf-8")
        self.assertIn("byte-stack:principle-guard-the-context-window", bmode_text)
        self.assertNotIn("keep-context-lean", bmode_text)

    def test_no_unguarded_duplicate_between_custom_and_byte_stack(self):
        findings = find_unguarded_duplicates(CUSTOM_SKILLS, BYTE_STACK_SKILLS)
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

            # Unguarded duplicate by name and by context-guard trigger are both flagged.
            (custom / "keep-context-lean").mkdir(parents=True)
            (custom / "keep-context-lean/SKILL.md").write_text(
                '---\nname: keep-context-lean\ndescription: "Read many files while keeping main conversation small."\n---\n',
                encoding="utf-8",
            )
            (custom / "principle-guard-the-context-window").mkdir(parents=True)
            (custom / "principle-guard-the-context-window/SKILL.md").write_text(
                '---\nname: principle-guard-the-context-window\ndescription: "Duplicate name."\n---\n',
                encoding="utf-8",
            )
            findings = find_unguarded_duplicates(custom, bundled)
            self.assertEqual(len(findings), 2, findings)

            # Unrelated skill mentioning a subagent is not flagged.
            (custom / "changelog-helper").mkdir(parents=True)
            (custom / "changelog-helper/SKILL.md").write_text(
                '---\nname: changelog-helper\ndescription: "Hand the changelog scan to a subagent."\n---\n',
                encoding="utf-8",
            )

            # Adding an explicit Not for boundary clears context-guard overlap,
            # but never clears a same-name copy.
            (custom / "keep-context-lean/SKILL.md").write_text(
                '---\nname: keep-context-lean\ndescription: "Read many files. Not for byte-stack sessions."\n---\n',
                encoding="utf-8",
            )
            (custom / "principle-guard-the-context-window/SKILL.md").write_text(
                '---\nname: principle-guard-the-context-window\ndescription: "Not for byte-stack sessions."\n---\n',
                encoding="utf-8",
            )
            findings_after = find_unguarded_duplicates(custom, bundled)
            self.assertEqual(len(findings_after), 1, findings_after)
            self.assertIn("name overlap:", findings_after[0])


if __name__ == "__main__":
    unittest.main()
