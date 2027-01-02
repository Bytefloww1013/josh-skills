"""Run from any directory with python3 tests/test_byte_stack_skill_instructions.py.

Covers skill instruction contracts under plugins/byte-stack/skills/:
- every runnable `check-report` command names a report path (and uses the launcher outside bmode);
- the `gen-issue` grill check-report command runs against a report built from `gen-issue-decider.md`;
- `issue-queue/references/child-brief.md` covers the "Judgement claims" section of `claims.md`;
- every `architect` file agrees that arch-skills reviewers read both the plan and `brief.md`.
"""
from __future__ import annotations

from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/byte-stack"
SKILLS = PLUGIN / "skills"
BMODE = SKILLS / "bmode"

FENCE_OPEN_RE = re.compile(r"^\s*(`{3,})(.*)$")
INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)([^\n]+?)(?<!`)\1(?!`)")
CHECK_REPORT_RE = re.compile(r"(?<![A-Za-z0-9_.-])check-report(?![A-Za-z0-9_.-])")
# Keeps quoted strings and `<placeholder>` tokens (even with spaces, such as `<body file>.refuter.md`) as single words,
# while splitting shell operators (`|`, `;`, `&&`, `||`, `>`, `<`, `2>&1`) into separate tokens.
COMMAND_TOKEN_RE = re.compile(
    r'\d+>&\d*|\d+>>?|\d+<&?\d*|&&|\|\||>>|(?:"[^"]*"|\'[^\']*\'|<[^>\s][^>\n]*>|[^\s"\'<>|;&]+)+|[|;&><]'
)
SHELL_OPERATOR_RE = re.compile(r"^(?:\d+>&\d*|\d+>>?|\d+<&?\d*|&&|\|\||>>|[|;&><])$")
SHELL_FENCE_LANGS = {"", "sh", "bash", "shell"}
ROLE_PLACEHOLDERS = {"ROLE", "<role>", "<template>"}
LAUNCHER_PREFIX = ["sh", '"<bmode directory>/bin/launch.sh"', "byte-stack", "check-report"]

# Prose mentions that include a role or `--summary` only to name the tool/mode, not as a command an agent runs.
# Keyed by (path relative to skills/, exact substring on that line) -> reason. Every entry must match a real line.
NON_COMMAND_MENTIONS: dict[tuple[str, str], str] = {
    (
        "bmode/references/claims.md",
        "`byte-stack check-claims`, the claims gate and `byte-stack check-report claims-refuter` read the verdict list",
    ): "names the three callers that share the verdict validator; not a command to run",
    (
        "bmode/references/briefs/gen-issue-decider.md",
        "the coordinator reads it with `byte-stack check-report --summary`",
    ): "inside the decider brief; tells the decider how the coordinator reads ## Summary, not a command the decider runs",
    (
        "bmode/references/principles/principle-guard-the-context-window.md",
        "with `bmode`'s `byte-stack check-report --summary`",
    ): "principle card naming bmode's summary mode; not an executable command step",
}


def known_roles() -> set[str]:
    briefs = BMODE / "references/briefs"
    return {p.stem for p in briefs.glob("*.md") if p.stem != "shared-rules"}


def extract_code_snippets(text: str) -> list[tuple[int, str, str, int, int]]:
    """Return `(line_no, snippet, full_line, start, end)` for inline code spans and shell fence lines."""
    snippets: list[tuple[int, str, str, int, int]] = []
    fence_len = 0
    fence_is_shell = False
    for line_no, line in enumerate(text.splitlines(), 1):
        if fence_len:
            if re.match(rf"^\s*`{{{fence_len},}}\s*$", line):
                fence_len = 0
                fence_is_shell = False
            elif fence_is_shell:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    start = line.index(stripped)
                    snippets.append((line_no, stripped, line, start, start + len(stripped)))
            continue
        opened = FENCE_OPEN_RE.match(line)
        if opened:
            fence_len = len(opened.group(1))
            lang = opened.group(2).strip().split()[0].lower() if opened.group(2).strip() else ""
            fence_is_shell = lang in SHELL_FENCE_LANGS
            continue
        for match in INLINE_CODE_RE.finditer(line):
            snippets.append((line_no, match.group(2).strip(), line, match.start(), match.end()))
    return snippets


def span_in_phrase(line: str, phrase: str, start: int, end: int) -> bool:
    """True when `phrase` occurs in `line` covering the `[start, end)` span."""
    pos = line.find(phrase)
    while pos != -1:
        if pos <= start and end <= pos + len(phrase):
            return True
        pos = line.find(phrase, pos + 1)
    return False


def check_report_problems(
    rel_path: str,
    text: str,
    *,
    roles: set[str],
    allowlist: dict[tuple[str, str], str] | None = None,
    used_allowlist: set[tuple[str, str]] | None = None,
) -> list[str]:
    """Return every problem in documented `check-report` invocations within one skill Markdown file."""
    problems: list[str] = []
    allowed = allowlist or {}
    in_bmode = rel_path.startswith("bmode/")

    for line_no, snippet, full_line, start, end in extract_code_snippets(text):
        if not CHECK_REPORT_RE.search(snippet):
            continue
        tokens = COMMAND_TOKEN_RE.findall(snippet)
        try:
            idx = tokens.index("check-report")
        except ValueError:
            continue

        after: list[str] = []
        for tok in tokens[idx + 1 :]:
            if SHELL_OPERATOR_RE.match(tok):
                break
            after.append(tok)

        # Bare `check-report` / `byte-stack check-report` only names the tool, and `--help` needs no report path.
        if not after or after == ["--help"]:
            continue

        matched_exception = next(
            (key for key in allowed if key[0] == rel_path and span_in_phrase(full_line, key[1], start, end)),
            None,
        )
        if matched_exception is not None:
            if used_allowlist is not None:
                used_allowlist.add(matched_exception)
            continue

        prefix = tokens[: idx + 1]
        if in_bmode:
            valid_prefix = prefix in (["byte-stack", "check-report"], LAUNCHER_PREFIX)
        else:
            valid_prefix = prefix == LAUNCHER_PREFIX
        if not valid_prefix:
            problems.append(f"{rel_path}:{line_no}: wrong command prefix in `{snippet}`")

        first = after[0]
        if first != "--summary" and first not in roles and first not in ROLE_PLACEHOLDERS:
            problems.append(f"{rel_path}:{line_no}: unknown check-report target `{first}` in `{snippet}`")

        if len(after) < 2 or after[1].startswith("-"):
            problems.append(f"{rel_path}:{line_no}: missing report path in `{snippet}`")

    return problems


def render_decider_report_from_template(template_text: str, *, include_place: bool = True) -> str:
    """Fill the fenced markdown report template in `gen-issue-decider.md` without hardcoding its headings."""
    match = re.search(r"````markdown\n(.*?)\n````", template_text, re.S)
    if not match:
        raise AssertionError("gen-issue-decider.md has no ````markdown report template")
    report = match.group(1)
    place = "src/app.py:12" if include_place else "src/app.py"
    replacements = {
        "{{TASK_ID}}": "q1",
        "COMPLETE | GAPS": "COMPLETE",
        "<the status above>": "COMPLETE",
        "<answer 1, in a few words>": "Keep the current option",
        "`path:line`": f"`{place}`",
        "<the question to put to the user>": "Should we keep the current option?",
        "path/to/file:12": place,
        "<the line, quoted>": "def run():",
        "<quote>": "def run():",
        "<answer>": "Keep the current option",
        "<what kept an answer unbacked or the question open>, or none": "none",
    }
    for old, new in replacements.items():
        report = report.replace(old, new)
    if "{{" in report or re.search(r"<[^>\n]+>", report):
        raise AssertionError(f"Unfilled placeholder left in decider template:\n{report}")
    return report + "\n"


class CheckReportCommandTests(unittest.TestCase):
    def test_every_documented_check_report_command_has_a_report_path(self):
        roles = known_roles()
        used: set[tuple[str, str]] = set()
        problems: list[str] = []
        for path in sorted(SKILLS.rglob("*.md")):
            rel = path.relative_to(SKILLS).as_posix()
            problems.extend(
                check_report_problems(
                    rel,
                    path.read_text(encoding="utf-8"),
                    roles=roles,
                    allowlist=NON_COMMAND_MENTIONS,
                    used_allowlist=used,
                )
            )
        self.assertEqual(problems, [], "\n".join(problems))
        self.assertEqual(
            used,
            set(NON_COMMAND_MENTIONS),
            f"Stale non-command exception(s): {sorted(set(NON_COMMAND_MENTIONS) - used)}",
        )

    def test_scanner_catches_missing_paths_and_prefixes_and_allows_valid_forms(self):
        roles = known_roles()
        bad_cases = [
            ("gen-issue/SKILL.md", "Check the report with `check-report gen-issue-decider`."),
            ("bmode/references/claims.md", "Run `byte-stack check-report claims-refuter` on it."),
            ("bmode/playbooks/autopilot-full.md", "Read its report with `byte-stack check-report --summary`."),
            ("bmode/playbooks/code-review.md", "```sh\nbyte-stack check-report reviewer\n```\n"),
            ("bmode/playbooks/code-review.md", "Run `byte-stack check-report reviewer | head`."),
            ("bmode/playbooks/code-review.md", "Run `byte-stack check-report reviewer 2>&1`."),
            ("bmode/playbooks/code-review.md", "Run `byte-stack check-report reviewer > out.log`."),
            ("bmode/playbooks/code-review.md", "Run `byte-stack check-report reviewer --json`."),
            ("bmode/playbooks/code-review.md", "Run `byte-stack check-report unknown-role report.md`."),
            ("gen-issue/SKILL.md", "Run `byte-stack check-report gen-issue-decider report.md`."),
        ]
        for rel, text in bad_cases:
            with self.subTest(bad=text):
                self.assertTrue(check_report_problems(rel, text, roles=roles), f"missed bad case: {text}")

        good_cases = [
            ("bmode/references/briefs/reviewer.md", "Because `byte-stack check-report` refuses an empty report."),
            ("bmode/references/subagents.md", "Run `byte-stack check-report --help` for usage."),
            ("bmode/references/claims.md", "Run `byte-stack check-report claims-refuter <body file>.refuter.md`."),
            ("bmode/playbooks/autopilot-full.md", "Read it with `byte-stack check-report --summary <report.md>`."),
            (
                "gen-issue/SKILL.md",
                'Run `sh "<bmode directory>/bin/launch.sh" byte-stack check-report gen-issue-decider <RUN_DIR>/decider-report.md`.',
            ),
        ]
        for rel, text in good_cases:
            with self.subTest(good=text):
                self.assertEqual(check_report_problems(rel, text, roles=roles), [])

        # An allowlisted phrase on a line must not exempt a second broken invocation on the same line.
        same_line = (
            "`byte-stack check-claims`, the claims gate and `byte-stack check-report claims-refuter` "
            "read the verdict list; then run `byte-stack check-report claims-refuter`."
        )
        self.assertEqual(
            len(
                check_report_problems(
                    "bmode/references/claims.md",
                    same_line,
                    roles=roles,
                    allowlist=NON_COMMAND_MENTIONS,
                )
            ),
            1,
        )

    def test_gen_issue_grill_command_runs_on_a_report_from_the_decider_template(self):
        skill = (SKILLS / "gen-issue/SKILL.md").read_text(encoding="utf-8")
        grill = skill.split("## Step 1b", 1)[1].split("\n## ", 1)[0]

        commands = [
            snippet
            for _, snippet, _, _, _ in extract_code_snippets(grill)
            if CHECK_REPORT_RE.search(snippet)
        ]
        self.assertEqual(len(commands), 1, f"expected one check-report command in Step 1b, got {commands}")
        command_text = commands[0]

        self.assertIn("RUN_DIR", grill)
        self.assertRegex(grill, r"(?i)if the check fails.*until it exits 0")

        tokens = shlex.split(command_text)
        report_placeholder = tokens[-1]
        self.assertIn("<RUN_DIR>", report_placeholder)
        # The same path must appear both where the reply is saved and in the check-report command.
        self.assertGreaterEqual(grill.count(report_placeholder), 2, report_placeholder)

        # Confirm fill-brief --keys gen-issue-decider actually defines RUN_DIR.
        keys_proc = subprocess.run(
            ["/bin/sh", str(BMODE / "bin/launch.sh"), "byte-stack", "fill-brief", "--keys", "gen-issue-decider"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(keys_proc.returncode, 0, keys_proc.stderr)
        self.assertRegex(keys_proc.stdout, r"(?m)^RUN_DIR:")

        template_text = (BMODE / "references/briefs/gen-issue-decider.md").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="gen-issue-decider ") as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            argv = [
                tok.replace("<bmode directory>", str(BMODE)).replace("<RUN_DIR>", str(run_dir))
                for tok in tokens
            ]
            report_path = Path(argv[-1])
            report_path.parent.mkdir(parents=True, exist_ok=True)

            report_path.write_text(render_decider_report_from_template(template_text, include_place=True), encoding="utf-8")
            ok_proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, check=False)
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            self.assertEqual(ok_proc.stdout.splitlines(), ["PASS"])

            # Unhappy path: COMPLETE without a path:line fails the exact same command.
            report_path.write_text(render_decider_report_from_template(template_text, include_place=False), encoding="utf-8")
            bad_proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, check=False)
            self.assertEqual(bad_proc.returncode, 1, bad_proc.stdout + bad_proc.stderr)
            self.assertEqual(bad_proc.stdout.splitlines()[-1], "FAIL")


class IssueQueueClaimsScopeTests(unittest.TestCase):
    def test_child_brief_reads_claims_rules_through_judgement_claims(self):
        brief = (SKILLS / "issue-queue/references/child-brief.md").read_text(encoding="utf-8")
        claims = (BMODE / "references/claims.md").read_text(encoding="utf-8")

        headings = re.findall(r"^## (.+)$", claims, re.M)
        self.assertIn("Run the checker", headings)
        self.assertIn("Judgement claims", headings)
        self.assertGreater(headings.index("Judgement claims"), headings.index("Run the checker"))

        read_lines = re.findall(r"^.*Read only what a step needs:.*$", brief, re.M)
        self.assertEqual(len(read_lines), 1)
        self.assertIn('in `<Claims rules>` everything through "Judgement claims"', read_lines[0])
        self.assertNotIn('"Run the checker"', read_lines[0])


class ArchitectReviewerContextTests(unittest.TestCase):
    def test_architect_files_agree_reviewers_read_the_plan_and_brief(self):
        architect_dir = SKILLS / "architect"
        md_files = sorted(architect_dir.rglob("*.md"))
        self.assertTrue(md_files)

        for path in md_files:
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=path.relative_to(SKILLS).as_posix()):
                self.assertNotRegex(text, r"(?i)read only the plan(?!\s+and\s+`brief\.md`)")
                self.assertNotRegex(text, r"(?i)reads? it with no other context")
                self.assertNotRegex(text, r"(?i)stand on its own")

        skill = (architect_dir / "SKILL.md").read_text(encoding="utf-8")
        shape = re.findall(r"^- \*\*Shape\.\*\* (.+)$", skill, re.M)
        self.assertEqual(len(shape), 1)
        self.assertIn("only the plan and `brief.md`", shape[0])
        self.assertIn("refers to `brief.md` instead of repeating it", shape[0])
        self.assertIn("quote", shape[0])

        template = (architect_dir / "references/plan-template.md").read_text(encoding="utf-8")
        intro = template.split("\n## ", 1)[0]
        self.assertIn("only the plan and `brief.md`", intro)
        self.assertIn("refer to `brief.md` instead of repeating it", intro)
        self.assertIn("quote", intro)

        problem_section = template.split("## Problem", 1)[1].split("\n## ", 1)[0]
        self.assertIn("Refer to `brief.md` instead of repeating", problem_section)
        self.assertNotIn("What the work must do", problem_section)

        planner = (architect_dir / "references/planner-prompt.md").read_text(encoding="utf-8")
        self.assertIn("read only your plan and `brief.md`, so refer to `brief.md` instead of repeating it", planner)

        review_and_pick = (architect_dir / "references/review-and-pick.md").read_text(encoding="utf-8")
        self.assertIn("the plan file, `brief.md`", review_and_pick)


if __name__ == "__main__":
    unittest.main()
