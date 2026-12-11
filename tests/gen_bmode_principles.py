#!/usr/bin/env python3
"""Generate the Principles table in bmode/SKILL.md from the principle-*/SKILL.md leaves.

The leaf frontmatter `description` is the single source of each trigger: hosts route on it, and
bmode shows the same words. A row's trigger is the description's first sentence, verbatim. The
Principle column is the leaf's H1. Area and row order live in LAYOUT below.

Usage: python3 tests/gen_bmode_principles.py [--check] [--skills-dir DIR]
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

from test_byte_stack_routing import parse_skill_frontmatter

SKILLS_DIR = Path(__file__).resolve().parents[1] / "plugins/byte-stack/skills"
REGENERATE = "python3 tests/gen_bmode_principles.py"
HEADER = "| Area | Principle | Skill | Trigger |"
SEPARATOR = "| --- | --- | --- | --- |"
TRIGGER_RE = re.compile(r"(Apply \S.*?[.?!])(?=\s|$)")

# bmode's grouping and row order. Each principle-* skill appears exactly once.
LAYOUT = (
    ("Core", (
        "laziness-protocol",
        "foundational-thinking",
        "redesign-from-first-principles",
        "attack-the-premise",
        "subtract-before-you-add",
        "minimize-reader-load",
        "outcome-oriented-execution",
        "experience-first",
        "exhaust-the-design-space",
        "build-the-lever",
    )),
    ("Architecture", (
        "model-the-domain",
        "boundary-discipline",
        "type-system-discipline",
        "make-operations-idempotent",
        "migrate-callers-then-delete-legacy-apis",
        "separate-before-serializing-shared-state",
    )),
    ("Verification", (
        "prove-it-works",
        "fix-root-causes",
        "sequence-verifiable-units",
        "test-behavior-not-implementation",
        "explain-the-number",
    )),
    ("Delegation", (
        "guard-the-context-window",
        "never-block-on-the-human",
    )),
    ("Meta", (
        "encode-lessons-in-structure",
    )),
)


class TableError(Exception):
    pass


def leaf_row(skills_dir: Path, area: str, skill: str) -> str:
    path = skills_dir / skill / "SKILL.md"
    if not path.is_file():
        raise TableError(f"{skill}: missing SKILL.md")
    meta, body = parse_skill_frontmatter(path.read_text(encoding="utf-8"), skill)
    match = TRIGGER_RE.match(str(meta.get("description", "")))
    if match is None:
        raise TableError(f"{skill}: description must start with 'Apply ' and end its first sentence with . ? or !")
    trigger = match.group(1)
    title = next((line[2:].strip() for line in body.splitlines() if line.startswith("# ")), "")
    if not title:
        raise TableError(f"{skill}: SKILL.md has no H1")
    if "|" in trigger + title:
        raise TableError(f"{skill}: H1 or trigger contains '|'")
    return f"| {area} | {title} | `byte-stack:{skill}` | {trigger} |"


def render_rows(skills_dir: Path) -> list[str]:
    listed = [f"principle-{name}" for _, names in LAYOUT for name in names]
    present = sorted(p.parent.name for p in skills_dir.glob("principle-*/SKILL.md"))
    if sorted(listed) != present or len(set(listed)) != len(listed):
        missing = sorted(set(present) - set(listed))
        stale = sorted(set(listed) - set(present))
        raise TableError(f"LAYOUT is out of step with principle-* skills: unlisted {missing}, absent {stale}")
    return [leaf_row(skills_dir, area, f"principle-{name}") for area, names in LAYOUT for name in names]


def replace_table(text: str, rows: list[str]) -> str:
    lines = text.split("\n")
    if lines.count(HEADER) != 1:
        raise TableError("bmode/SKILL.md must hold the Principles table header exactly once")
    start = lines.index(HEADER) + 1
    if start >= len(lines) or lines[start] != SEPARATOR:
        raise TableError("bmode/SKILL.md Principles table header is not followed by its separator row")
    end = start + 1
    while end < len(lines) and lines[end].startswith("|"):
        end += 1
    return "\n".join(lines[: start + 1] + rows + lines[end:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the bmode Principles table from the principle-* leaves.")
    parser.add_argument("--check", action="store_true", help="exit 1 if the table differs; write nothing")
    parser.add_argument("--skills-dir", type=Path, default=SKILLS_DIR, help="byte-stack skills directory")
    args = parser.parse_args(argv)

    bmode = args.skills_dir / "bmode/SKILL.md"
    try:
        current = bmode.read_text(encoding="utf-8")
        updated = replace_table(current, render_rows(args.skills_dir))
    except OSError:
        print("error: cannot read bmode/SKILL.md or a principle SKILL.md under --skills-dir", file=sys.stderr)
        return 2
    except (ValueError, TableError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if updated == current:
        return 0
    if args.check:
        print(f"bmode/SKILL.md Principles table is out of date with the principle-* leaves; run: {REGENERATE}",
              file=sys.stderr)
        return 1
    bmode.write_text(updated, encoding="utf-8")
    print("updated bmode/SKILL.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
